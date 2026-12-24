"""Tools, page reading, settings and budgets."""
import json
import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path

import httpx

from archiver import agent, config, pages
from archiver.budget import Budget, BudgetExceeded, Cancelled
from archiver.llm.messages import Completion, Message, Usage
from archiver.services import Browser, Converter, Scanner, ServiceError

from .support import CATALOG, SITE, PipelineCase, archive_step, html, pdf

DRIVE_ID = "a" * 33


class Tools(PipelineCase):
    def test_registry_lookup(self):
        box = self.toolbox()
        self.assertEqual(self.call(box, "look_up_institution", subject="school")["name"], "Barre High")
        self.assertEqual(self.call(box, "look_up_institution", subject="agency")["name"], "Barre Unified")
        self.assertEqual(self.call(box, "look_up_institution", subject="supervising_agency")["error"], "not_in_registry")

    def test_survey_puts_curriculum_first(self):
        answer = self.call(self.toolbox(), "survey_site", url=SITE)
        self.assertEqual(answer["best_links"][0]["url"], CATALOG)
        self.assertNotIn(SITE + "lunch", answer["pages_opened"])

    def test_a_site_from_search_can_be_confirmed_and_then_archived_from(self):
        new = "http://www.barrehighschool.net/"
        self.search.results = [new, "http://10.0.0.1/"]
        self.web.pages |= {new: html("Welcome"), new + "map.pdf": pdf("Curriculum map")}
        box = self.toolbox()
        self.assertEqual([r["url"] for r in self.call(box, "web_search", query="Barre High")["results"]], [new])
        self.assertEqual(self.call(box, *archive_step(new + "map.pdf")[:1], **archive_step(new + "map.pdf")[1])["error"], "out_of_scope")
        self.assertEqual(self.call(box, "confirm_website", url=new, role="school", evidence="Name and address match")["covers"], "barrehighschool.net")
        self.assertEqual(self.call(box, *archive_step(new + "map.pdf")[:1], **archive_step(new + "map.pdf")[1])["outcome"], "new")

    def test_hosted_documents_are_downloaded_as_files(self):
        shared = f"https://docs.google.com/document/d/{DRIVE_ID}/edit"
        self.web.pages[SITE] = html(f'<a href="{shared}">Syllabus</a>')
        self.web.pages[f"https://docs.google.com/document/d/{DRIVE_ID}/export?format=docx"] = pdf("Syllabus")  # the type comes from the contents
        box = self.toolbox()
        self.call(box, "open_page", url=SITE)
        name, arguments = archive_step(shared, classification="syllabus")
        self.assertEqual(self.call(box, name, **arguments)["outcome"], "new")

    def test_rendered_pages(self):
        self.web.pages[SITE + "app"] = b"<html><script></script><script></script><script></script><body>Loading</body></html>"
        self.browser.pages[SITE + "app"] = {"html": html('<a href="/files/map.pdf">Curriculum map</a>').decode(), "notes": ["clicked 'Courses'"]}
        box = self.toolbox()
        self.assertIn("render_page", self.call(box, "open_page", url=SITE + "app")["hint"])
        answer = self.call(box, "render_page", url=SITE + "app", clicks=["Courses"])
        self.assertEqual((answer["links"][0]["text"], answer["browser_notes"]), ("Curriculum map", ["clicked 'Courses'"]))
        name, arguments = archive_step(SITE + "app", rendered=True)
        self.assertEqual(self.call(box, name, **arguments)["file_type"], "html")
        self.browser.pages[SITE + "file"] = {"html": "<html><head></head><body></body></html>"}
        name, arguments = archive_step(SITE + "file", rendered=True)
        self.assertEqual(self.call(box, name, **arguments)["error"], "empty_page")

    def test_reviewing_and_reading_documents(self):
        self.web.pages[CATALOG] = pdf("Catalog. " + "word " * 3000)
        box = self.toolbox()
        name, arguments = archive_step(academic_year="2019-2020")
        answer = self.call(box, name, **arguments)
        self.assertIn("does not appear", answer["check"])
        part = self.call(box, "read_document", document_id=answer["document_id"], text_from=6000)
        self.assertEqual((len(part["text"]), part["continue_from"]), (6000, 12000))
        self.call(box, "review_document", document_id=answer["document_id"], relevance="rejected", relevance_reason="It is a lunch menu")
        self.assertEqual(box.state.row("SELECT relevance FROM document")["relevance"], "rejected")
        self.assertTrue([f for f in self.archived_files() if f.endswith(".pdf")], "rejecting deletes nothing")


class Pages(unittest.TestCase):
    def test_links_and_text(self):
        page = pages.parse("""<title>T</title><h2>Docs</h2><a href="a.pdf#p2">Course catalog</a><a href="mailto:x@y.org">Mail</a>
            <iframe src="https://docs.google.com/document/d/x/pub"></iframe><script>var hidden = 1</script><p>Shown</p>""", "http://example.org/x/")
        self.assertEqual(page.links[0].brief(), {"url": "http://example.org/x/a.pdf", "text": "Course catalog", "section": "Docs"})
        self.assertEqual(len(page.links), 2)
        self.assertIn("Shown", page.text)
        self.assertNotIn("hidden", page.text)

    def test_sharing_links(self):
        for url, expected in [
            (f"https://docs.google.com/spreadsheets/d/{DRIVE_ID}/edit?gid=0", f"https://docs.google.com/spreadsheets/d/{DRIVE_ID}/export?format=xlsx"),
            (f"https://docs.google.com/presentation/d/{DRIVE_ID}/view", f"https://docs.google.com/presentation/d/{DRIVE_ID}/export/pptx"),
            (f"https://drive.google.com/file/d/{DRIVE_ID}/view", f"https://drive.google.com/uc?export=download&id={DRIVE_ID}"),
            (f"https://drive.google.com/open?id={DRIVE_ID}", f"https://drive.google.com/uc?export=download&id={DRIVE_ID}"),
            ("https://www.dropbox.com/s/abc/x.pdf?dl=0", "https://www.dropbox.com/s/abc/x.pdf?dl=1"),
            ("https://example.org/file/d/x", "https://example.org/file/d/x")]:
            self.assertEqual(pages.download_address(url), expected)

    def test_school_years(self):
        self.assertEqual(pages.school_years("2025-26, 2025–2026, 2024/25; not 2020-2025 or 802-555-2025-2099"), ["2025-2026", "2024-2025"])
        self.assertEqual(pages.year_basis("2025-2026", {"source_url": "x", "document_text": "Fall 2025"}), "document_text")
        self.assertEqual(pages.year_basis("2025-2026", {"source_url": "x"}), "model_judgment")
        self.assertIsNone(pages.year_basis(None, {}))


class Settings(unittest.TestCase):
    def load(self, text, **options):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "local.toml"
            path.write_text(text)
            return config.load(path, **options)

    def test_overrides(self):
        s = self.load("[limits]\ntool_calls = 5\n", concurrency=3)
        self.assertEqual((s.limits.tool_calls, s.workers.concurrency), (5, 3))
        self.assertEqual(s.limits.pages, config.load().limits.pages)

    def test_mistakes_are_errors(self):
        for text in ("[limits]\ntoolcalls = 5\n", "[limits]\ntokens = -1\n", "[model]\nprofile = 'none'\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.load(text)


class Conversations(unittest.TestCase):
    def test_long_conversations_lose_only_old_results(self):
        messages = [Message("user", "start"), Message("assistant", native=["reasoning"])] + [Message("tool", "x" * 1000, call_id=str(n)) for n in range(15)]
        self.assertIs(agent.shorten(messages, 100_000), messages)
        shorter = agent.shorten(messages, 5000)
        self.assertEqual(shorter[0].text, "start")
        self.assertEqual([len(m.text) == 1000 for m in shorter[2:]], [False] * 5 + [True] * 10)
        self.assertIsNone(shorter[1].native, "reasoning about text that has changed cannot be sent back")
        self.assertIs(agent.shorten(shorter, 5000), shorter, "the same results are not shortened twice")


class Budgets(unittest.TestCase):
    def test_limits(self):
        limits, clock = config.load().limits.model_copy(update={"seconds": 10, "pages": 2, "tokens": 100}), [0]
        budget = Budget(limits, clock=lambda: clock[0])
        budget.spend("pages", 2)
        with self.assertRaisesRegex(BudgetExceeded, "pages"):
            budget.spend("pages")
        budget.count_request(True, 1.0, Completion(usage=Usage(input=90, output=20)))
        with self.assertRaisesRegex(BudgetExceeded, "tokens"):
            budget.before_model_call()
        clock[0] = 11
        with self.assertRaisesRegex(BudgetExceeded, "seconds"):
            budget.check()
        budget.cancel.set()
        with self.assertRaises(Cancelled):
            budget.check()


    def test_unknown_usage_is_not_reported_as_zero(self):
        budget = Budget(config.load().limits)
        budget.count_request(True, 1.0, Completion())
        report = budget.report()
        self.assertEqual({report[k] for k in ("tokens", "input_tokens", "output_tokens", "reasoning_tokens", "estimated_cost_usd", "api_equivalent_usd")}, {None})
        budget.count_request(True, 1.0, Completion(usage=Usage(input=5, output=1)))
        report = budget.report()
        self.assertEqual((report["tokens"], report["model_requests"], report["model_requests_without_usage"]), (6, 2, 1))


class ServiceClients(unittest.TestCase):
    def setUp(self):
        self.settings = config.load().services

    def browser(self, status, body):
        return Browser(self.settings, httpx.MockTransport(lambda _: httpx.Response(status, content=body)))

    def test_answers_are_checked(self):
        for status, body, code in ((200, b"not json", "service_bad_answer"), (200, b"[]", "service_bad_answer"), (200, b'{"html": 1}', "service_bad_answer"),
                                   (200, b'{"code": "page_failed"}', "page_failed"), (504, b'{"code": "job_timeout"}', "job_timeout")):
            with self.subTest(body=body), self.assertRaises(ServiceError) as caught:
                self.browser(status, body).render("http://example.org/")
            self.assertEqual(caught.exception.code, code)

    def test_files_are_sent_to_the_converter(self):
        seen = {}

        def handler(request):
            seen.update(url=str(request.url), length=request.headers["content-length"], body=request.read())
            return httpx.Response(200, json={"status": "complete"})
        with tempfile.NamedTemporaryFile() as file:
            file.write(b"%PDF-data")
            file.flush()
            Converter(self.settings, httpx.MockTransport(handler)).convert(file.name, "pdf")
        self.assertEqual((seen["url"], seen["length"], seen["body"]), ("http://converter:8080/convert?type=pdf", "9", b"%PDF-data"))

    def scan(self, answer):
        """A small imitation of clamd that checks how the file was sent."""
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        received = []

        def serve():
            connection, _ = server.accept()
            with connection, connection.makefile("rb") as stream:
                received.append(stream.read(10))
                while size := struct.unpack("!I", stream.read(4))[0]:
                    received.append(stream.read(size))
                connection.sendall(answer)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        settings = self.settings.model_copy(update={"clamd_host": "127.0.0.1", "clamd_port": server.getsockname()[1], "scan_timeout_seconds": 5})
        with tempfile.NamedTemporaryFile() as file:
            file.write(b"contents")
            file.flush()
            try:
                return Scanner(settings).scan(file.name)
            finally:
                thread.join(5)
                self.assertEqual(received, [b"zINSTREAM\0", b"contents"])

    def test_scanner(self):
        self.assertIsNone(self.scan(b"stream: OK\0"))
        self.assertEqual(self.scan(b"stream: Eicar-Test FOUND\0"), "Eicar-Test")
        for answer in (b"INSTREAM size limit exceeded. ERROR\0", b"", b"stream: OK FOUND ERROR\0"):
            with self.subTest(answer=answer), self.assertRaises(ServiceError):
                self.scan(answer)
        with self.assertRaises(ServiceError):
            Scanner(self.settings.model_copy(update={"clamd_host": "127.0.0.1", "clamd_port": 1})).healthy()


class Fixtures(unittest.TestCase):
    def test_the_example_answers_file_is_valid(self):
        from archiver.evaluate import Answers
        path = Path(__file__).parent / "example_answers.json"
        self.assertEqual(len(Answers.model_validate(json.loads(path.read_text())).schools), 2)
