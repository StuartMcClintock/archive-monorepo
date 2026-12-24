"""Whole runs with a scripted model: storage, provenance, versions, statuses, failures, concurrency and reports."""
import json
import threading
import time
from pathlib import Path

from archiver import evaluate, manifest, reports, runner
from archiver.llm.contract import LLMError
from archiver.llm.messages import Completion, Usage
from archiver.state import AlreadyRunning
from registry.query import Registry

from .support import CATALOG, DISTRICT, FINISH, OTHER_ID, SCHOOL_ID, SITE, SURVEY, PipelineCase, archive_step, html, pdf

FOLDER = "VT/public/barre-high__nces-sch-5000001"


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class Collection(PipelineCase):
    def test_a_document_is_archived_with_its_provenance(self):
        m = self.collect(SURVEY, archive_step(), FINISH)
        self.assertEqual((m["status"], m["reason"], len(m["documents"])), ("success", None, 1))
        d = m["documents"][0]
        self.assertEqual((d["outcome"], d["classification"], d["academic_year"], d["academic_year_basis"]),
                         ("new", "course_catalog", "2025-2026", "source_url"))
        version = Path(self.settings.paths.archive) / d["folder"]
        self.assertTrue(d["folder"].startswith(f"{FOLDER}/documents/course-catalog__2025-26-course-catalog__"))
        original = version / "original" / "course-catalog-2025-26.pdf"
        self.assertEqual(original.read_bytes(), self.web.pages[CATALOG])
        self.assertEqual(original.stat().st_mode & 0o222, 0, "originals are read-only")
        self.assertIn("Algebra I", (version / "content.md").read_text())
        self.assertIn("Algebra I", read(version / "content.json")["document"]["text"])
        meta = read(version / "metadata.json")
        self.assertEqual((meta["institution"]["institution_id"], meta["institution"]["name"]), (SCHOOL_ID, "Barre High"))
        self.assertEqual((meta["source"]["url"], meta["source"]["found_on"]), (CATALOG, SITE + "academics"))
        self.assertEqual((meta["file"]["original_filename"], meta["file"]["type"], meta["file"]["sha256"]), ("Course Catalog 2025-26.pdf", "pdf", d["sha256"]))
        self.assertEqual((meta["extraction"]["tool"], meta["extraction"]["tool_version"], meta["extraction"]["status"]), ("fake", "1", "complete"))
        self.assertEqual(meta["virus_scan"]["status"], "clean")

    def test_the_manifest_explains_the_run(self):
        m = self.collect(SURVEY, archive_step(), FINISH)
        folder = Path(self.settings.paths.archive) / FOLDER
        self.assertEqual(read(folder / "manifest.json"), json.loads(json.dumps(m)))
        self.assertTrue((folder / "runs" / f"{m['run_id']}.json").exists())
        self.assertEqual({w["role"] for w in m["websites"]}, {"school", "district"})
        self.assertIn(SITE + "academics", [p["url"] for p in m["pages_explored"]])
        self.assertEqual((m["usage"]["model_requests"], m["usage"]["input_tokens"], m["usage"]["estimated_cost_usd"]), (3, 300, None))
        self.assertEqual((m["model"]["provider"], m["model"]["backend"], m["model"]["requested"], m["model"]["reported"], m["model"]["effort"]),
                         ("anthropic", "api", "scripted", ["scripted-1"], None))
        self.assertEqual([c["tool"] for c in m["tool_calls"]], ["survey_site", "archive_document", "finish"])
        self.assertFalse(list(Path(self.settings.paths.quarantine).rglob("*.part")), "quarantine is emptied")

    def test_statuses(self):
        self.assertEqual(self.collect(SURVEY, archive_step(), archive_step(SITE + "missing.pdf"), FINISH)["status"], "partial")
        for page in "abcd":
            self.web.pages[SITE + page] = html("Nothing")
        opens = [("open_page", {"url": SITE + page}) for page in "abcd"]
        self.assertEqual(self.collect(*opens, FINISH, school=OTHER_ID)["status"], "no_relevant_materials")

    def test_an_unreachable_site_is_not_reported_as_having_nothing(self):
        self.web.pages[SITE] = self.web.pages[DISTRICT] = (500, {}, b"")
        m = self.collect(FINISH)
        self.assertEqual((m["status"], m["documents"]), ("inaccessible", []))
        self.assertIn("http_error", {f["code"] for f in m["failures"]})

    def test_running_out_of_budget_keeps_what_was_archived(self):
        self.settings = self.configure(limits={"tool_calls": 2})
        m = self.collect(SURVEY, archive_step(), FINISH)
        self.assertEqual((m["status"], m["reason"], len(m["documents"])), ("budget_exhausted", "limit reached: tool_calls", 1))

    def test_a_crash_is_reported_and_leaves_no_claim(self):
        def crash(_request):
            raise RuntimeError("model is down")
        self.assertEqual(self.collect(SURVEY, archive_step(), crash)["status"], "failed")
        self.assertEqual(self.running.state.rows("SELECT * FROM active_run"), [])
        self.assertEqual(self.collect(("open_page", {"url": SITE}), FINISH)["status"], "success")  # the archived catalog was checked again

    def test_a_model_that_stops_calling_tools_does_not_loop(self):
        m = self.collect("I think", "that I", "am done")
        self.assertEqual((m["status"], m["usage"]["model_requests"]), ("failed", 3))

    def test_finishing_too_early_is_refused(self):
        m = self.collect(FINISH, SURVEY, archive_step(), FINISH)
        self.assertEqual([c["outcome"] for c in m["tool_calls"]], ["too_early", "ok", "ok", "ok"])

    def test_unknown_ids_and_districts_are_refused(self):
        self.assertIn("no institution", self.collect(school="nces:sch:999")["reason"])
        self.assertIn("not a school", self.collect(school="nces:lea:5000001")["reason"])

    def test_a_listed_address_that_moved_is_followed_only_if_the_new_site_fits(self):
        moved = (301, {"location": "http://www.newbarre.org/"}, b"")
        self.web.pages |= {SITE: moved, "http://www.newbarre.org/": html("Welcome")}
        m = self.collect(FINISH)
        self.assertIn(("http://www.newbarre.org/", "redirect"), [(w["url"], w["source"]) for w in m["websites"]])
        self.web.pages["http://www.newbarre.org/"] = b"<html><title>Casino</title><body>" + b"Play now. " * 50 + b"</body></html>"
        m = self.collect(FINISH, school=OTHER_ID)
        self.assertNotIn("http://www.newbarre.org/", [w["url"] for w in m["websites"]])


class Versions(PipelineCase):
    LOOK = ("open_page", {"url": SITE})

    def versions(self):
        return self.running.state.rows("SELECT * FROM version")

    def test_changed_documents_get_a_new_version_and_the_old_one_stays(self):
        first = self.collect(SURVEY, archive_step(), FINISH)["documents"][0]
        self.assertEqual(self.collect(self.LOOK, FINISH)["documents"][0]["outcome"], "unchanged")
        self.assertEqual(len(self.versions()), 1)
        self.web.pages[CATALOG] = pdf("Barre High course catalog 2025-2026, revised. Algebra I. English 9. Chemistry.")
        second = self.collect(self.LOOK, FINISH)["documents"][0]
        self.assertEqual((second["outcome"], second["document_id"], second["versions_held"]), ("new_version", first["document_id"], 2))
        for d in (first, second):
            self.assertTrue((Path(self.settings.paths.archive) / d["folder"] / "original" / d["original"]).exists())
        self.assertNotEqual(first["folder"], second["folder"])

    def test_next_years_edition_does_not_inherit_this_years_date(self):
        address = SITE + "files/catalog.pdf"
        self.web.pages[address] = pdf("Course catalog 2025-2026")
        first = self.collect(SURVEY, archive_step(address), FINISH)["documents"][0]
        self.assertEqual((first["academic_year"], first["academic_year_basis"]), ("2025-2026", "document_text"))
        self.web.pages[address] = pdf("Course catalog 2026-2027")
        second = self.collect(self.LOOK, FINISH)["documents"][0]
        self.assertEqual((second["outcome"], second["academic_year"]), ("new_version", None))
        old = read(Path(self.settings.paths.archive) / first["folder"] / "metadata.json")
        self.assertEqual(old["description"]["academic_year"], "2025-2026")

    def test_a_document_that_disappears_is_kept_and_listed(self):
        self.collect(SURVEY, archive_step(), FINISH)
        del self.web.pages[CATALOG]
        m = self.collect(self.LOOK, ("finish", dict(FINISH[1], known_gaps=["The catalog is gone"])))
        self.assertEqual([d["source_url"] for d in m["not_seen_this_run"]], [CATALOG])
        self.assertEqual(len(self.versions()), 1)

    def test_web_pages_are_compared_by_their_visible_text(self):
        page = SITE + "graduation"
        self.web.pages[page] = html("<script>token=1</script><h1>Graduation requirements</h1>")
        step = archive_step(page, title="Graduation requirements", classification="graduation_requirements")
        d = self.collect(SURVEY, step, FINISH)["documents"][0]
        self.assertTrue(d["original"].endswith(".html.txt"), "a saved page must not run when opened")
        self.web.pages[page] = html("<script>token=2</script><h1>Graduation requirements</h1>")
        self.assertEqual(self.collect(self.LOOK, FINISH)["documents"][0]["outcome"], "unchanged")
        self.web.pages[page] = html("<h1>Graduation requirements: 24 credits</h1>")
        self.assertEqual(self.collect(self.LOOK, FINISH)["documents"][0]["outcome"], "new_version")

    def test_the_same_file_at_two_addresses_is_one_document(self):
        copy = SITE + "files/copy.pdf"
        self.web.pages[copy] = self.web.pages[CATALOG]
        m = self.collect(SURVEY, archive_step(), archive_step(copy), FINISH)
        self.assertEqual((len(m["documents"]), m["documents"][0]["outcome"]), (1, "new"))
        self.assertEqual(len(self.running.state.rows("SELECT * FROM document_url")), 2)

    def test_each_school_has_its_own_copy(self):
        for identifier in (SCHOOL_ID, OTHER_ID):
            self.collect(SURVEY, archive_step(), FINISH, school=identifier)
        self.assertEqual(len([f for f in self.archived_files() if f.endswith("course-catalog-2025-26.pdf")]), 2)


class Failures(PipelineCase):
    def test_a_failed_conversion_keeps_the_original_and_can_be_repeated(self):
        self.converter.error = "service_unavailable"
        m = self.collect(SURVEY, archive_step(), FINISH)
        self.assertEqual((m["status"], m["documents"][0]["extraction_status"]), ("partial", "failed"))
        self.assertTrue(any(f.endswith("original/course-catalog-2025-26.pdf") for f in self.archived_files()))
        self.converter.error, requests = None, len(self.web.requests)
        self.assertEqual([r["extraction"] for r in runner.reprocess(self.settings, self.running, SCHOOL_ID)], ["complete"])
        self.assertEqual(len(self.web.requests), requests, "extracting again downloads nothing")
        meta = read(Path(self.settings.paths.archive) / m["documents"][0]["folder"] / "metadata.json")
        self.assertEqual([a["status"] for a in meta["extraction_history"]], ["failed", "complete"])

    def test_a_later_failure_does_not_replace_good_text(self):
        d = self.collect(SURVEY, archive_step(), FINISH)["documents"][0]
        self.converter.error = "service_timeout"
        runner.reprocess(self.settings, self.running, SCHOOL_ID)
        folder = Path(self.settings.paths.archive) / d["folder"]
        self.assertIn("Algebra I", (folder / "content.md").read_text())
        self.assertEqual(read(folder / "metadata.json")["extraction"]["status"], "complete")

    def test_infected_files_never_reach_the_archive(self):
        self.scanner.finds = {b"Algebra": "Test.Signature"}
        m = self.collect(SURVEY, archive_step(), FINISH)
        self.assertEqual((m["status"], m["documents"]), ("inaccessible", []))
        self.assertIn("malware", {f["code"] for f in m["failures"]})
        self.assertFalse([f for f in self.archived_files() if f.endswith(".pdf")])
        self.assertEqual(len(list((Path(self.settings.paths.quarantine) / "infected").iterdir())), 1)

    def test_nothing_is_archived_when_the_scanner_is_down(self):
        self.scanner.error = "scan_unavailable"
        self.assertEqual(self.collect(SURVEY, archive_step(), FINISH)["documents"], [])
        self.settings = self.configure(services={"scan_required": False})
        d = self.collect(SURVEY, archive_step(), FINISH)["documents"][0]
        self.assertEqual(d["virus_scan"], {"status": "not_scanned", "reason": "scan_unavailable"})

    def test_sign_in_pages_and_student_records_are_caught(self):
        self.web.pages[SITE + "portal"] = b'<html><body>Sign in <input type="password"></body></html>'
        self.web.pages[SITE + "roster.pdf"] = pdf("123-45-6789 223-45-6789 323-45-6789")
        m = self.collect(SURVEY, archive_step(SITE + "portal"), archive_step(SITE + "roster.pdf"), FINISH)
        self.assertIn("sign_in_required", {f["code"] for f in m["failures"]})
        self.assertTrue(m["documents"][0]["extraction"]["privacy_review_needed"])


class Concurrency(PipelineCase):
    def test_schools_run_at_the_same_time_and_do_not_affect_each_other(self):
        self.settings = self.configure(concurrency=2)
        together = threading.Barrier(2, timeout=20)

        def meet(_request):
            together.wait()  # passes only if both schools are running
            return SURVEY

        def crash(_request):
            raise RuntimeError("broken")
        self.scripts = [[meet, archive_step(), FINISH], [meet, crash]]
        services = self.services()
        _, results = runner.collect(self.settings, services, [SCHOOL_ID, OTHER_ID])
        self.assertEqual(sorted(r["status"] for r in results), ["failed", "success"])
        self.assertEqual([r["institution_id"] for r in results], [SCHOOL_ID, OTHER_ID])

    def test_one_school_is_never_collected_twice_at_once(self):
        services, llm = self.services(), self.settings.llm
        services.state.add("batch", batch_id="b", started_at="now", settings="{}")
        first = services.state.start_run("b", SCHOOL_ID, llm, 0.2)
        with self.assertRaises(AlreadyRunning):
            services.state.start_run("b", SCHOOL_ID, llm, 60)
        time.sleep(0.3)  # the first claim has now expired, as after a crash
        services.state.start_run("b", SCHOOL_ID, llm, 60)
        self.assertEqual(services.state.row("SELECT status, reason FROM run WHERE run_id = ?", first), {"status": "failed", "reason": "interrupted"})


class ModelFailures(PipelineCase):
    def test_a_used_up_subscription_stops_the_batch_and_keeps_the_work(self):
        self.settings = self.configure(backend="cli")
        self.scripts = [[SURVEY, archive_step(), LLMError("subscription_exhausted", "weekly limit")]]
        services = self.services()
        _, results = runner.collect(self.settings, services, [SCHOOL_ID, OTHER_ID])
        first, second = results
        self.assertEqual((first["status"], len(first["documents"]), first["usage"]["model_error"]), ("failed", 1, "subscription_exhausted"))
        self.assertIn("weekly limit", first["reason"])
        self.assertEqual((second["run_id"], second["status"]), (None, "failed"))
        self.assertIn("subscription_exhausted", second["reason"])
        self.assertEqual(len(self.backend.seen), 3, "no request follows the one that reported the limit")
        # Once there is allowance again, the same school continues from what is archived.
        again = self.collect(("open_page", {"url": SITE}), FINISH)
        self.assertEqual((again["status"], again["documents"][0]["outcome"]), ("success", "unchanged"))

    def test_a_temporary_failure_ends_only_one_school(self):
        self.scripts = [[LLMError("transient")], [SURVEY, archive_step(), FINISH]]
        _, results = runner.collect(self.settings, self.services(), [SCHOOL_ID, OTHER_ID])
        self.assertEqual([r["status"] for r in results], ["failed", "success"])

    def test_an_unusable_answer_is_asked_for_again_a_few_times(self):
        cut = Completion(status="incomplete", usage=Usage(input=5, output=5))
        bad = LLMError("invalid_response", "cut off", completion=cut)
        m = self.collect(bad, SURVEY, archive_step(), FINISH)
        self.assertEqual((m["status"], m["usage"]["model_requests_failed"], m["usage"]["input_tokens"]), ("success", 1, 305))
        self.assertIn("cut off", self.backend.seen[1].messages[-1].text)
        self.assertEqual(self.collect(bad, bad, bad, school=OTHER_ID)["usage"]["model_requests"], 3)
        refused = LLMError("invalid_response", completion=Completion(status="refused"))
        self.assertEqual(self.collect(refused, school=OTHER_ID)["usage"]["model_requests"], 1)

    def test_calls_with_unreadable_arguments_are_answered_and_counted(self):
        self.settings = self.configure(limits={"tool_calls": 3})
        m = self.collect(*[("open_page", None)] * 4)
        self.assertEqual((m["status"], m["usage"]["model_requests"]), ("budget_exhausted", 4))
        self.assertIn("invalid_arguments", self.backend.seen[1].messages[-1].text)


class Reports(PipelineCase):
    def build(self, *steps):
        m = self.collect(*steps)
        folder = reports.build(self.running.state, self.running.archive, self.settings.paths.reports, self.batch_id,
                               [{"institution_id": "nces:sch:999", "status": "failed", "reason": "unknown", "run_id": None}])
        return m, folder

    def test_the_report_covers_every_school(self):
        m, folder = self.build(SURVEY, archive_step(), FINISH)
        data = read(folder / "report.json")
        self.assertEqual((data["totals"]["schools"], data["totals"]["documents"], data["totals"]["by_status"]), (2, 1, {"success": 1}))
        self.assertIsNone(data["totals"]["estimated_cost_usd"])
        page = (folder / "schools" / f"{m['run_id'].lower()}.html").read_text()
        for expected in ("2025-26 Course Catalog", CATALOG, "extracted text", "original (pdf"):
            self.assertIn(expected, page)
        self.assertIn("nces:sch:999", (folder / "index.html").read_text())
        again = reports.build(self.running.state, self.running.archive, self.settings.paths.reports, self.batch_id)
        self.assertEqual(read(again / "report.json")["totals"], data["totals"])

    def test_outside_text_cannot_add_scripts_or_unsafe_links(self):
        attack = '<script>alert(1)</script>"><img src=x onerror=alert(1)>\u202e'
        self.web.pages[SITE] = html('<a href="javascript:alert(1)">Curriculum</a><a href="/academics">Academics</a>', "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.web.pages[CATALOG] = pdf("Algebra " + attack)
        _, folder = self.build(SURVEY, archive_step(title="Catalog " + attack), FINISH)
        pages = [p.read_text() for p in folder.rglob("*.html")]
        self.assertEqual(len(pages), 3)
        for page in pages:
            self.assertIn("default-src 'none'", page)
            for forbidden in ("<script", "<img", "javascript:", "\u202e"):
                self.assertNotIn(forbidden, page.lower())


class Evaluation(PipelineCase):
    def test_scores(self):
        m = self.collect(SURVEY, archive_step(), FINISH)
        answers = evaluate.Answers(schools=[evaluate.SchoolAnswers(
            institution_id=SCHOOL_ID, stratum="public_high", reviewed_on="2026-12-23", judgments={m["documents"][0]["document_id"]: {"relevant": True}},
            materials=[{"title": "Catalog", "urls": [CATALOG.replace("http://www.", "https://")], "classification": "course_catalog",
                        "phrases": ["algebra i", "Underwater basketry"]},
                       {"title": "Missing", "urls": [SITE + "map.pdf"], "classification": "curriculum_map"}]),
            evaluate.SchoolAnswers(institution_id=OTHER_ID)])
        result = evaluate.evaluate(self.running.state, self.running.archive, answers)
        overall = result["overall"]
        self.assertEqual({k: overall[k]["value"] for k in ("discovery_recall", "precision", "classification_accuracy", "extraction_completeness")},
                         {"discovery_recall": 0.5, "precision": 1.0, "classification_accuracy": 1.0, "extraction_completeness": 0.5})
        self.assertEqual((overall["schools"], len(result["not_evaluated"]), result["schools"][0]["missed"]), (1, 1, ["Missing"]))
        self.assertIsNone(overall["mean_cost_usd"])

    def test_sampling_is_repeatable_and_has_no_duplicates(self):
        with Registry(self.path) as registry:
            first, second = (evaluate.sample(registry, 5, 7) for _ in range(2))
        self.assertEqual(first, second)
        self.assertEqual({(s.institution_id, s.stratum) for s in first.schools}, {(SCHOOL_ID, "public_high"), (OTHER_ID, "public_high")})
        self.assertEqual(len(first.schools), 2)


class Status(PipelineCase):
    def test_rules(self):
        base = dict(error=None, budget_limit=None, documents=1, document_failures=0, finished=True, official_pages=9, gaps=[])
        for expected, changes in [
            ("success", {}), ("failed", {"error": "X"}), ("budget_exhausted", {"budget_limit": "pages"}), ("partial", {"document_failures": 1}),
            ("partial", {"gaps": ["g"]}), ("partial", {"finished": False}), ("no_relevant_materials", {"documents": 0}),
            ("inaccessible", {"documents": 0, "document_failures": 1}), ("inaccessible", {"documents": 0, "official_pages": 0}),
            ("inaccessible", {"documents": 0, "gaps": ["g"]}), ("failed", {"documents": 0, "finished": False})]:
            with self.subTest(expected=expected, **changes):
                self.assertEqual(manifest.decide(**dict(base, **changes))[0], expected)
