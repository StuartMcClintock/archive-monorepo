"""Stand-ins for the web, the browser, the converter, the scanner and the model. Nothing here uses the network."""
import json
import logging
import threading
from pathlib import Path

import httpx

from archiver import config, runner
from archiver.archive import Archive
from archiver.budget import Budget
from archiver.fetch import Fetcher, Pacer
from archiver.llm.client import Client
from archiver.llm.contract import LLMConfig
from archiver.llm.messages import Access, Completion, ToolCall, Usage
from archiver.scope import Scope
from archiver.services import ServiceError
from archiver.state import State
from archiver.tools import Toolbox

from .test_registry import Case, agency, grades, school

logging.getLogger("archiver").addHandler(logging.NullHandler())
logging.getLogger("archiver").propagate = False

SITE, DISTRICT = "http://www.barrehigh.org/", "http://www.barreschools.org/"
SCHOOL_ID, OTHER_ID = "nces:sch:5000001", "nces:sch:5000002"
CATALOG = SITE + "files/Course%20Catalog%202025-26.pdf"
ADDRESS = "Barre High, 1 Main St, Barre, VT 05641. Phone (802) 555-0100. "
FILLER = "We are a public school that serves students in grades nine through twelve. " * 5


def pdf(text):
    return b"%PDF-1.4\n" + text.encode()


def html(body, title="Barre High"):
    return f"<!DOCTYPE html><html><head><title>{title}</title></head><body>{body}<p>{ADDRESS}{FILLER}</p></body></html>".encode()


class Body(httpx.SyncByteStream):
    """httpx reads `content=` early, which would hide the raw stream that the fetcher measures."""

    def __init__(self, data):
        self.data = data

    def __iter__(self):
        for start in range(0, len(self.data), 1000):
            yield self.data[start:start + 1000]


class Web:
    """Addresses and what they answer: bytes, (status, headers, bytes), an exception, or a list used one item at a time."""

    def __init__(self, pages):
        self.pages, self.requests, self.lock = dict(pages), [], threading.Lock()

    def __call__(self, request):
        url = str(request.url)
        with self.lock:
            self.requests.append(url)
            answer = self.pages.get(url, (404, {}, b""))
            if isinstance(answer, list):
                answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, bytes):
            kind = "application/pdf" if answer.startswith(b"%PDF") else "text/html; charset=utf-8"
            answer = (200, {"content-type": kind}, answer)
        status, headers, data = answer
        return httpx.Response(status, headers=headers, stream=Body(data))


class FakeBrowser:
    def __init__(self):
        self.pages, self.requests = {}, []

    def render(self, url, clicks=()):
        self.requests.append((url, list(clicks)))
        if url not in self.pages:
            raise ServiceError("page_failed")
        return {"final_url": url, "status": 200, "title": "", "downloads": [], "notes": [], **self.pages[url]}


class FakeConverter:
    def __init__(self):
        self.error, self.calls = None, []

    def convert(self, path, kind):
        self.calls.append((Path(path), kind))
        if self.error:
            raise ServiceError(self.error)
        text = Path(path).read_bytes().removeprefix(b"%PDF-1.4\n").decode()
        return {"status": "complete", "tool": "fake", "tool_version": "1", "markdown": text, "document": {"text": text}, "limitations": [], "pages": 1}


class FakeScanner:
    def __init__(self):
        self.finds, self.error = {}, None

    def scan(self, path):
        if self.error:
            raise ServiceError(self.error)
        data = Path(path).read_bytes()
        return next((name for marker, name in self.finds.items() if marker in data), None)


class FakeSearch:
    def __init__(self, results=()):
        self.results = list(results)

    def search(self, _query):
        return [dict(url=u, title="", description="") for u in self.results]


class ScriptedBackend:
    """A model backend that plays back scripts, one per conversation, in the order in which the conversations start.

    A step is a (tool, arguments) pair, a list of pairs, plain text, an exception to raise, or a function that returns one of these.
    """

    def __init__(self, scripts):
        self.scripts, self.running, self.seen, self.lock = scripts, {}, [], threading.Lock()

    def preflight(self):
        return Access("api_key", "scripted")

    def complete(self, request):
        with self.lock:
            self.seen.append(request)
            number = len(self.seen)
            if len(request.messages) == 1:
                self.running[request.messages[0].text] = list(self.scripts.pop(0))
            steps = self.running[request.messages[0].text]
            if not steps:
                raise AssertionError("the script has no more steps")
            step = steps.pop(0)
        if callable(step):
            step = step(request)
        if isinstance(step, Exception):
            raise step
        usage = Usage(input=100, output=10)
        if isinstance(step, str):
            return Completion(text=step, usage=usage, model="scripted-1")
        calls = step if isinstance(step, list) else [step]
        return Completion(usage=usage, model="scripted-1", calls=tuple(ToolCall(f"call-{number}-{n}", name, arguments) for n, (name, arguments) in enumerate(calls)))


def archive_step(url=CATALOG, **changes):
    return "archive_document", dict(dict(
        url=url, title="2025-26 Course Catalog", classification="course_catalog", relevance="relevant", relevance_reason="Describes every course",
        applies_to="this_school", applicability_reason="Published on the school's own site", academic_year="2025-2026"), **changes)


SURVEY = ("survey_site", {"url": SITE})
FINISH = ("finish", {"summary": "Explored the school and district sites and archived what was relevant."})


class PipelineCase(Case):
    """A registry with two schools, a small fake web, and temporary folders."""

    def setUp(self):
        super().setUp()
        self.source("ccd_agency_directory", [agency("5000001", "Barre Unified", WEBSITE=DISTRICT)])
        self.source("ccd_school_directory", [
            school("500000100001", "Barre High", WEBSITE=SITE, **grades("9", "10", "11", "12")),
            school("500000100002", "Barre Tech", WEBSITE=SITE, **grades("9", "10", "11", "12"))])
        self.update()
        self.web = Web({
            SITE: html('<h2>Academics</h2><a href="/academics">Academics</a> <a href="/lunch">Lunch menu</a>'),
            SITE + "academics": html('<a href="/files/Course%20Catalog%202025-26.pdf">Course Catalog 2025-26</a>'),
            CATALOG: pdf("Barre High course catalog 2025-2026. Algebra I. English 9."),
            DISTRICT: html("<p>Barre Unified</p>", "Barre Unified"),
        })
        self.browser, self.converter, self.scanner, self.search = FakeBrowser(), FakeConverter(), FakeScanner(), FakeSearch()
        self.slept, self.scripts = [], []
        self.settings = self.configure()

    def configure(self, limits=(), files=(), network=(), services=(), concurrency=1, **llm):
        s = config.load()
        root = Path(self.folder)
        paths = s.paths.model_copy(update=dict(registry=Path(self.path), **{n: root / n for n in ("archive", "quarantine", "state", "reports")}))
        llm = LLMConfig(**dict(dict(provider="anthropic", backend="api", model="scripted", max_retries=0, max_concurrency=concurrency), **llm))
        return s.model_copy(update=dict(
            llm=llm, paths=paths, limits=s.limits.model_copy(update=dict(limits)), files=s.files.model_copy(update=dict(files)),
            network=s.network.model_copy(update=dict(network)), services=s.services.model_copy(update=dict(services)),
            workers=s.workers.model_copy(update={"concurrency": concurrency})))

    def fetcher(self, budget):
        return Fetcher(self.settings.network, budget, transport=httpx.MockTransport(self.web), pacer=Pacer(sleep=lambda _: None), sleep=self.slept.append)

    def services(self):
        state = State(self.settings.paths.state)
        self.addCleanup(state.close)
        self.backend = ScriptedBackend(self.scripts)
        return runner.Services(state=state, archive=Archive(self.settings.paths.archive, state), browser=self.browser, converter=self.converter,
                               scanner=self.scanner, search=self.search, make_fetcher=self.fetcher,
                               model=Client(self.settings.llm, self.backend, self.settings.models.get(self.settings.llm.model), sleep=lambda _: None))

    def collect(self, *steps, school=SCHOOL_ID):
        """Run one school with one script and return its manifest."""
        self.scripts.append(steps)
        self.running = self.services()
        self.batch_id, results = runner.collect(self.settings, self.running, [school])
        return results[0]

    def toolbox(self):
        """A toolbox for calling tools directly, with the school's own site already official."""
        services = self.services()
        record, agencies = runner.look_up(self.settings.paths.registry, SCHOOL_ID)
        services.state.add("batch", batch_id="batch-test", started_at="now", settings="{}")
        run_id = services.state.start_run("batch-test", SCHOOL_ID, self.settings.llm, 60)
        services.archive.describe_school(record, agencies)
        budget = Budget(self.settings.limits)
        box = Toolbox(self.settings, services, record, agencies, run_id, budget, Scope(self.settings.network), self.fetcher(budget))
        box._add_site(SITE, "school", "registry", "test")
        return box

    def call(self, box, name, **arguments):
        return json.loads(box.call(name, arguments))["result"]

    def archived_files(self):
        root = Path(self.settings.paths.archive)
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
