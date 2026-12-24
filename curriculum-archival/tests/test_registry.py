"""Run with: python3 -m unittest tests.test_registry"""
import csv
import io
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile

from registry import adapters, build, fetch, readers, validate
from registry.query import Registry

GRADE_FIELDS = [f"G_{g}_OFFERED" for g in adapters.GRADES]
quiet = lambda *_: None


def grades(*offered, status="No"):
    if status == "Not reported":
        return dict({f: "Not reported" for f in GRADE_FIELDS}, NOGRADES=status, GSLO="M", GSHI="M", LEVEL="Not reported")
    return dict({f"G_{g}_OFFERED": "Yes" if g in offered else "No" for g in adapters.GRADES}, NOGRADES=status,
                GSLO=offered[0].zfill(2) if offered else "N", GSHI=offered[-1].zfill(2) if offered else "N",
                LEVEL="High" if offered else "Not applicable")


STATUS = {"1": "Open", "2": "Closed", "3": "New", "5": "Changed Boundary/Agency"}


def place(**changes):
    return dict(dict(ST="VT", LSTREET1="1 Main St", LSTREET2="", LSTREET3="", LCITY="Barre", LSTATE="VT", LZIP="05641", LZIP4="",
                     MSTREET1="PO Box 1", MSTREET2="", MSTREET3="", MCITY="Barre", MSTATE="VT", MZIP="05641", MZIP4="",
                     PHONE="(802)555-0100", WEBSITE="http://example.org", EFFECTIVE_DATE="10/01/2025", OUT_OF_STATE_FLAG="No"), **changes)


def agency(leaid, name, kind="1", status="1", union="", **changes):
    return place(**dict(dict(FIPST=leaid[:2], LEAID=leaid, ST_LEAID="VT-" + leaid[2:], LEA_NAME=name, LEA_TYPE=kind, LEA_TYPE_TEXT="type " + kind,
                             UNION=union, SY_STATUS=status, SY_STATUS_TEXT=STATUS[status], UPDATED_STATUS_TEXT=STATUS[status],
                             CHARTER_LEA="NOTCHR", CHARTER_LEA_TEXT="Not a charter district", OPERATIONAL_SCHOOLS="1", **grades("9", "10")), **changes))


def school(ncessch, name, status="1", **changes):
    return place(**dict(dict(FIPST=ncessch[:2], NCESSCH=ncessch, SCHID=ncessch[:2] + ncessch[7:], ST_SCHID="VT-" + ncessch, SCH_NAME=name,
                             LEAID=ncessch[:7], SY_STATUS=status, SY_STATUS_TEXT=STATUS[status], UPDATED_STATUS_TEXT=STATUS[status],
                             SCH_TYPE="1", SCH_TYPE_TEXT="Regular School", CHARTER_TEXT="No", RECON_STATUS="No",
                             CHARTAUTH1="", CHARTAUTHN1="", CHARTAUTH2="", CHARTAUTHN2="", **grades("9", "10")), **changes))


def csv_text(rows):
    out = io.StringIO()
    writer = csv.DictWriter(out, list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def xlsx_bytes(rows):
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    body = "".join(f'<row r="{n}">' + "".join(f'<c r="{letters[i]}{n}" t="inlineStr"><is><t>{v}</t></is></c>' for i, v in enumerate(row) if v is not None)
                   + "</row>" for n, row in enumerate(rows, 1))
    main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as book:
        book.writestr("xl/workbook.xml", f'<workbook {main} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                      '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>')
        book.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        book.writestr("xl/worksheets/sheet1.xml", f"<worksheet {main}><sheetData>{body}</sheetData></worksheet>")
    return out.getvalue()


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.raw = os.path.join(folder.name, "raw")
        self.path = os.path.join(folder.name, "test.sqlite")
        self.sources = []

    def source(self, dataset, content, year="2025-2026", member="data.csv", status="final", version="1a", **extra):
        folder = f"{dataset}/{year}-{status}-{version}"
        os.makedirs(os.path.join(self.raw, folder), exist_ok=True)
        url = "https://example.gov/data.zip?" + folder
        path = os.path.join(self.raw, folder, url.rsplit("/", 1)[1])
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(member, content if isinstance(content, (str, bytes)) else csv_text(content))
        if not extra.get("manual"):
            fetch.describe(path, url)
        self.sources.append(dict(dataset=dataset, title=dataset, school_year=year, version=version, release_status=status, as_of_date=None,
                                 publication=None, url=url, landing_page=None, folder=folder, terms=None, documents=[], **extra))
        return path

    def update(self, curated="none"):
        return build.update(self.path, self.raw, {"publisher": "NCES", "releases": self.sources}, curated, quiet)

    def registry(self):
        registry = Registry(self.path)
        self.addCleanup(registry.db.close)
        return registry

    def checks(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        return validate.validate(db, self.raw, {"releases": self.sources})


class ImportTests(Case):
    def test_values_are_kept_and_unknown_differs_from_no(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.source("ccd_school_directory", [
            school("500000100001", "Reported High", WEBSITE="", LSTREET2="Room 2"),
            school("500000100002", "Unreported", CHARTER_TEXT="Not applicable", LSTREET1="No Address", **grades(status="Not reported")),
            school("500000100003", "Program", WEBSITE="http://12 Main Street", **grades(status="Yes"))])
        self.update()
        r = self.registry()
        a, b, c = (r.get(f"nces:sch:500000{n}") for n in (1, 2, 3))
        self.assertEqual((a["offers_09"], a["offers_12"], a["grades_status"], a["lowest_grade"]), (1, 0, "reported", "09"))
        self.assertEqual((b["offers_09"], b["grades_status"], b["lowest_grade"]), (None, "not_reported", None))
        self.assertEqual((c["offers_09"], c["grades_status"]), (0, "none_offered"))
        self.assertEqual((a["is_charter"], b["is_charter"], b["null_reasons"]["is_charter"]), (0, None, "not_applicable"))
        self.assertEqual((a["website"], a["null_reasons"]["website"], a["street"]), (None, "blank", "1 Main St, Room 2"))
        self.assertEqual((b["street"], b["null_reasons"]["street"]), (None, "placeholder: No Address"))
        self.assertEqual((c["website"], c["null_reasons"]["website"]), (None, "not_a_web_address: http://12 Main Street"))
        original = list(r.source("nces:sch:5000003").values())[0][0]
        self.assertEqual((original["WEBSITE"], original["NOGRADES"], original["LZIP"]), ("http://12 Main Street", "Yes", "05641"))
        for row in r.sql("SELECT * FROM snapshot"):
            reasons = json.loads(row["null_reasons"])
            self.assertEqual({k for k, v in row.items() if v is None}, set(reasons))

    def test_similar_institutions_are_not_merged(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.source("ccd_school_directory", [school("500000100001", "Lincoln High"), school("500000100002", "Lincoln High")])
        self.update()
        self.assertEqual(len(self.registry().search("lincoln")), 2)
        self.assertIn("1 groups (2 schools)", [c["detail"] for c in self.checks().checks if c["check"] == "Possible duplicates"][0])

    def test_reimport_does_nothing_and_changed_files_are_refused(self):
        path = self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.assertEqual(len(self.update()), 1)
        self.assertEqual(self.update(), [])
        with open(path, "ab") as stream:
            stream.write(b"x")
        with self.assertRaisesRegex(RuntimeError, "has changed since"):
            self.update()

    def test_a_bad_file_leaves_the_database_unchanged(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.update()
        self.source("ccd_school_directory", [school("500000100001", "Good"), school("50000010000", "Bad ID", SCHID="")])
        with self.assertRaisesRegex(ValueError, "data row 2.*not 12 digits"):
            self.update()
        self.assertEqual(self.registry().sql("SELECT count(*) n FROM source_record"), [{"n": 1}])

    def test_layout_changes_are_reported(self):
        rows = [agency("5000001", "Barre")]
        del rows[0]["SY_STATUS"]
        self.source("ccd_agency_directory", rows)
        with self.assertRaisesRegex(readers.SourceFormatError, "no SY_STATUS column"):
            self.update()

    def test_failed_rebuild_keeps_the_old_database(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.update()
        self.source("ccd_school_directory", "NCESSCH\n1\n")
        with self.assertRaises(readers.SourceFormatError):
            build.rebuild(self.path, raw=self.raw, sources={"publisher": "NCES", "releases": self.sources}, log=quiet)
        self.assertEqual(self.registry().get("5000001")["name"], "Barre")


class RelationshipTests(Case):
    def test_union_members_and_their_schools(self):
        self.source("ccd_agency_directory", [agency("5000007", "Barre SU", "3", union="061"), agency("5000445", "Barre USD", "2", union="061"),
                                             agency("5000500", "Elsewhere", "2", union="099")])
        self.source("ccd_school_directory", [school("500044500001", "Spaulding High")])
        self.update()
        r = self.registry()
        self.assertEqual([s["name"] for s in r.schools_of("5000007")], ["Spaulding High"])
        self.assertEqual(r.sql("SELECT code, institution_id FROM discrepancy"),
                         [{"code": "supervisory_union_not_found", "institution_id": "nces:lea:5000500"}])

    def test_authorizers_need_matching_id_and_name(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre"), agency("5000002", "Cranston")])
        self.source("ccd_school_directory", [
            school("500000100001", "A", CHARTAUTH1="00001", CHARTAUTHN1="BARRE"),
            school("500000100002", "B", CHARTAUTH1="00002", CHARTAUTHN1="DAVIS DISTRICT")])
        self.update()
        self.assertEqual(self.registry().sql("SELECT authorizer_name, matched_institution_id FROM charter_authorizer ORDER BY 1"), [
            {"authorizer_name": "BARRE", "matched_institution_id": "nces:lea:5000001"},
            {"authorizer_name": "DAVIS DISTRICT", "matched_institution_id": None}])

    def test_curated_links(self):
        self.source("ccd_agency_directory", [agency("5000001", "Old", status="2"), agency("5000002", "New")])
        path = os.path.join(self.folder, "links.csv")
        with open(path, "w") as out:
            out.write("from_id,link_type,to_id,effective_date,evidence_url,note\nnces:lea:5000001,merged_into,nces:lea:5000002,2025-07-01,https://example.gov/x,\n")
        self.update(path)
        self.update(path)
        self.assertEqual(len(self.registry().sql("SELECT * FROM curated_link")), 1)


class HistoryTests(Case):
    def test_moves_renames_closures_and_out_of_order_imports(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre"), agency("5000002", "Montpelier")])
        self.source("ccd_school_directory", [school("500000200001", "Barre Academy", status="5"), school("500000100002", "Stays", status="2")])
        self.update()
        self.source("ccd_agency_directory", [agency("5000001", "Barre"), agency("5000003", "Gone")], year="2024-2025")
        self.source("ccd_school_directory", [school("500000100001", "Barre High"), school("500000100002", "Stays")], year="2024-2025")
        self.update()
        r = self.registry()
        moved = r.get("nces:sch:5000001")
        self.assertEqual((moved["name"], moved["nces_id"], moved["agency_name"], moved["first_year"]),
                         ("Barre Academy", "500000200001", "Montpelier", "2024-2025"))
        self.assertEqual(r.resolve("500000100001"), r.resolve("500000200001"))
        self.assertEqual([h["name"] for h in r.history("nces:sch:5000001")], ["Barre Academy", "Barre High"])
        changes = {(c["institution_id"], c["changed"]): (c["old_value"], c["new_value"]) for c in r.sql("SELECT * FROM institution_changes")}
        self.assertEqual(changes, {("nces:sch:5000001", "name"): ("Barre High", "Barre Academy"),
                                   ("nces:sch:5000001", "agency"): ("nces:lea:5000001", "nces:lea:5000002"),
                                   ("nces:sch:5000001", "status"): ("Open", "Changed Boundary/Agency"),
                                   ("nces:sch:5000002", "status"): ("Open", "Closed")})
        gone = r.get("5000003")
        self.assertEqual((gone["in_latest_release"], gone["last_year"]), (0, "2024-2025"))
        self.assertEqual([s["name"] for s in r.search("stays")], [])
        self.assertEqual([s["name"] for s in r.search("stays", operating=None)], ["Stays"])

    def test_final_release_outranks_preliminary_whatever_the_order(self):
        self.source("ccd_agency_directory", [agency("5000001", "Final name")])
        self.source("ccd_agency_directory", [agency("5000001", "Early name")], status="preliminary", version="2z")
        self.update()
        r = self.registry()
        self.assertEqual(r.get("5000001")["name"], "Final name")
        self.assertEqual(len(r.history("5000001")), 2)


class SupplementTests(Case):
    PRIVATE = [["PPIN", "NAME", "STREET", "CITY", "STATE", "ZIP", "CNTY", "NMCNTY", "LOCALE", "LAT", "LON", "CBSA", "NMCBSA", "CD"],
               ["00000033", "ST JAMES", "700 RAINS BLVD", "GADSDEN", "AL", "35901", "01055", "Etowah County", "13", "34.02", "-85.98", "N", "N", "0104"]]

    def private(self):
        self.source("edge_private_school", xlsx_bytes(self.PRIVATE), year="2023-2024", member="p.xlsx", version=None)

    def test_private_schools_have_no_public_agency(self):
        self.private()
        self.update()
        s = self.registry().get("00000033")
        self.assertEqual((s["kind"], s["zip"], s["latitude"], s["locale"], s["metro"], s["agency_id"], s["operating_basis"]),
                         ("private_school", "35901", 34.02, "City: small", None, None, "survey_respondent"))
        self.assertFalse(self.checks().failed)

    def test_optional_survey_file_adds_detail_and_keeps_location(self):
        self.private()
        row = dict(PPIN="00000033", PINST="ST JAMES CATHOLIC SCHOOL", PADDRS="PO BOX 5", PCITY="GADSDEN", PSTABB="AL", PZIP="35902", PZIP4="",
                   PPHONE="2565550100", PL_ADD="700 RAINS BLVD", PL_CIT="GADSDEN", PL_STABB="AL", PL_ZIP="35901", P415="1", LEVEL="1",
                   P430="1", RELIG="1", P305="120", NUMSTUDS="110", F_P305="0", **{f: "2" for f in adapters.PSS_GRADES.values()})
        row.update(P145="1", P155="1", P255="1")  # prekindergarten, kindergarten, grade 8
        self.source("pss_survey", [row], year="2023-2024", version=None, manual=True)
        self.update()
        s = self.registry().get("00000033")
        self.assertEqual((s["name"], s["street"], s["zip"], s["lowest_grade"], s["highest_grade"], s["offers_08"], s["offers_12"]),
                         ("ST JAMES CATHOLIC SCHOOL", "700 RAINS BLVD", "35901", "PK", "08", 1, 0))
        self.assertEqual((s["is_religious"], s["religious_orientation"], s["students"], s["latitude"]), (1, "Catholic", 110, 34.02))

    def test_survey_file_is_skipped_when_absent(self):
        self.private()
        os.remove(self.source("pss_survey", "PPIN\n", year="2023-2024", version=None, manual=True))
        self.assertEqual(len(self.update()), 1)

    def test_enrollment_keeps_missing_apart_from_zero(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.source("ccd_school_directory", [school("500000100001", "Empty"), school("500000100002", "Suppressed")])
        rows = []
        for number, count, flag in (("500000100001", "0", "Reported"), ("500000100002", "", "Suppressed")):
            for total in ["Subtotal 4 - By Grade"] + list(adapters.MEMBERSHIP_TOTALS):
                rows.append(dict(NCESSCH=number, STUDENT_COUNT=count, TOTAL_INDICATOR=total, DMS_FLAG=flag))
        self.source("ccd_school_membership", rows)
        self.update()
        r = self.registry()
        self.assertEqual([(r.get(f"nces:sch:500000{n}")["students"], r.get(f"nces:sch:500000{n}")["students_status"]) for n in (1, 2)],
                         [(0, "Reported"), (None, "Suppressed")])
        self.assertEqual(r.sql("SELECT source_rows, kept_rows FROM release WHERE dataset = 'ccd_school_membership'"), [{"source_rows": 6, "kept_rows": 4}])
        self.assertFalse(self.checks().failed)

    def test_headerless_location_file_with_quoted_delimiter(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.source("ccd_school_directory", [school("500000100001", "Bethel | pilotED")])
        line = '500000100001|5000001|"Bethel | pilotED"|50|1 Main St|Barre|VT|05641|50|50023|Washington County|33|44.19|-72.50|N|N|0|N|N|5000|N|N|2025-2026\n'
        self.source("edge_public_school", line, member="EDGE.TXT")
        self.update()
        self.assertEqual(self.registry().get("500000100001")["county"], "Washington County")
        self.assertEqual([c for c in self.checks().checks if c["check"].startswith("Location files")][0]["result"], "PASS")


class ValidationTests(Case):
    def test_tampering_is_detected(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.source("ccd_school_directory", [school("500000100001", "A")])
        self.update()
        self.assertFalse(self.checks().failed)
        for statement in ("UPDATE snapshot SET name = 'Changed' WHERE institution_id LIKE '%sch%'",
                          "UPDATE source_record SET field_values = replace(field_values, 'Barre', 'Berry')",
                          "DELETE FROM relationship WHERE type = 'administered_by'"):
            with self.subTest(statement):
                with open(self.path, "rb") as stream:
                    saved = stream.read()
                db = sqlite3.connect(self.path)
                db.execute(statement)
                db.commit()
                db.close()
                self.assertTrue(self.checks().failed)
                with open(self.path, "wb") as stream:
                    stream.write(saved)

    def test_published_totals_are_compared(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")], published={"operating_50_states_dc": 2, "source": "x"})
        self.update()
        self.assertTrue(self.checks().failed)


class QueryTests(Case):
    def test_reads_cannot_write_and_bad_input_is_explained(self):
        self.source("ccd_agency_directory", [agency("5000001", "Barre")])
        self.update()
        r = self.registry()
        with self.assertRaises(sqlite3.OperationalError):
            r.sql("DELETE FROM institution")
        with self.assertRaises(LookupError):
            r.get("0000000")
        with self.assertRaises(ValueError):
            r.search(offers="twelve")
        self.assertEqual(r.search('"'), [])
        self.assertEqual(len(r.search("barre", offers="9")), 1)


@unittest.skipUnless(os.path.exists(build.DATABASE), "the full database has not been built")
class FullDatabaseTests(unittest.TestCase):
    def test_known_institutions(self):
        with Registry() as r:
            self.assertEqual(r.get("4808940")["state"], "TX")
            self.assertEqual(r.get("010000500870")["name"], "Albertville Middle School")
            self.assertGreater(len(r.schools_of("0622710")), 700)


if __name__ == "__main__":
    unittest.main()
