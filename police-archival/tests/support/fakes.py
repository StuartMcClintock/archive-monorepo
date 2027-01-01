"""Fakes for everything outside the process: web servers, resolver, scanner and model."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
import unittest
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from police_archive.config import Configuration, Department, Settings
from police_archive.documents.dates import extract_spans
from police_archive.documents.scanner import ScannerError
from police_archive.gateway.app import create_app
from police_archive.gateway.core import GatewayCore, GatewayError
from police_archive.fetch.client import GatewayClient
from police_archive.llm.base import Decision, LlmError, ToolCall
from police_archive.llm.contract import LlmConfig
from police_archive.llm.session import RunModel
from police_archive.models import ScanRecord
from police_archive.network.connector import UpstreamError, UpstreamResponse
from police_archive.network.throttle import HostThrottle
from police_archive.orchestration.job import Dependencies
from police_archive.processing.client import SpoolExtractor
from police_archive.processing.extract import extract
from police_archive.processing.protocol import ProcessorJob
from police_archive.processing.service import ProcessorService
from police_archive.processing.worker import STATUS_FILE
from tests.support.documents import make_pdf, make_xlsx

SITES = Path(__file__).parent.parent / "fixtures" / "sites"
EICAR_STAND_IN = b"SYNTHETIC-MALWARE-MARKER"


async def no_sleep(_: float) -> None:
    return None


@dataclass
class Reply:
    body: bytes = b""
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    fail_after: int | None = None  # Break the connection after this many bytes.
    waited: float = 0.0


def html(body: bytes | str) -> Reply:
    data = body.encode() if isinstance(body, str) else body
    return Reply(data, headers={"content-type": "text/html; charset=utf-8"})


def pdf(text: str, etag: str | None = None) -> Reply:
    headers = {"content-type": "application/pdf"} | ({"etag": etag} if etag else {})
    return Reply(make_pdf(text), headers=headers)


class FakeUpstream:
    """An in-memory internet. A list of replies is served one per request; the last one repeats."""

    def __init__(self, replies: dict[str, Reply | list[Reply]] | None = None) -> None:
        self.replies: dict[str, Reply | list[Reply]] = dict(replies or {})
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.bodies: list[bytes | None] = []

    def urls(self) -> list[str]:
        return [url for _, url, _ in self.requests if not url.endswith("/robots.txt")]

    @asynccontextmanager
    async def open(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        body: bytes | None = None,
        *,
        render: bool = False,
    ) -> AsyncIterator[UpstreamResponse]:
        self.requests.append((method, url, headers))
        self.bodies.append(body)
        found = self.replies.get(url, Reply(status=404))
        if isinstance(found, list):
            found = found.pop(0) if len(found) > 1 else found[0]
        reply = found
        etag = reply.headers.get("etag")
        if etag and headers.get("If-None-Match") == etag:
            reply = Reply(status=304)

        async def stream() -> AsyncIterator[bytes]:
            sent = 0
            for start in range(0, len(reply.body), 1000):
                chunk = reply.body[start : start + 1000]
                if reply.fail_after is not None and sent + len(chunk) > reply.fail_after:
                    raise UpstreamError("transport_error", "synthetic disconnect")
                sent += len(chunk)
                yield chunk

        response_headers = {"content-length": str(len(reply.body))} | reply.headers
        yield UpstreamResponse(reply.status, response_headers, stream(), reply.waited)


class DroppingTransport(httpx.ASGITransport):
    """Turn an exception in the app into a broken connection, as a real server does."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await super().handle_async_request(request)
        except GatewayError as exc:
            raise httpx.RemoteProtocolError("connection closed mid-response") from exc


class FixtureScanner:
    """Offline stand-in for ClamAV. Not reachable from any production entry point."""

    def __init__(self, error: bool = False) -> None:
        self.error = error
        self.scanned = 0

    async def check_ready(self) -> str:
        return "FixtureScanner"

    async def scan(self, path: Path) -> ScanRecord:
        self.scanned += 1
        if self.error:
            raise ScannerError("synthetic scanner outage")
        infected = EICAR_STAND_IN in path.read_bytes()
        return ScanRecord(
            status="infected" if infected else "clean",
            engine="FixtureScanner",
            signature="Synthetic.Test" if infected else None,
            scanned_at="2024-01-01T00:00:00Z",
        )


def in_process_worker(
    job: ProcessorJob, source: Path, output_dir: Path, recognize: bool = True
) -> None:
    result = extract(job.format, source, output_dir, job.preview, recognize)
    (output_dir / STATUS_FILE).write_text(
        json.dumps({"status": result.status, "detail": result.detail, "outputs": result.outputs})
    )


class FixtureExtractor(SpoolExtractor):
    """The real spool client, with the processor loop driven from its poll step."""

    def __init__(
        self,
        quarantine: Path,
        staging: Path,
        worker: Callable[[ProcessorJob, Path, Path, bool], None] = in_process_worker,
    ) -> None:
        super().__init__(quarantine, staging, timeout_seconds=5, poll_seconds=0)
        (staging / "jobs").mkdir(parents=True, exist_ok=True)
        (staging / "results").mkdir(parents=True, exist_ok=True)
        self.service = ProcessorService(quarantine, staging, worker)

    async def _await_result(self, job: ProcessorJob) -> Any:
        self.service.process_pending()
        return await super()._await_result(job)


class RuleModel:
    """A deterministic stand-in for the LLM that reads the same observation a model would."""

    def __init__(self) -> None:
        self.observations: list[dict[str, Any]] = []

    async def decide(self, observation: str) -> Decision:
        seen = json.loads(observation)
        self.observations.append(seen)
        return Decision(calls=self.choose(seen)[:25], input_tokens=100, output_tokens=20)

    def choose(self, seen: dict[str, Any]) -> list[ToolCall]:
        calls: list[ToolCall] = []
        for source in seen["starting_points"]:
            if source["status"] == "new":
                calls.append(self._download(source, "calls_for_service_dataset"))
        page = seen["current_page"]
        for link in (page or {}).get("links", []):
            if link["status"] != "new":
                continue
            words = f"{link['text']} {link.get('heading', '')}"
            if not re.search(r"call|dispatch", words, re.I):
                continue
            if link["kind"] == "document":
                calls.append(self._download(link, "calls_for_service_log"))
            elif link["kind"] == "unsupported_file":
                calls.append(_call("report_unsupported", link, reason="archive file"))
            elif re.search(r"archive|log", link["text"], re.I):
                calls.append(_call("fetch_page", link))
        for link in (page or {}).get("unapproved_external_links", []):
            if link["status"] == "unapproved_host" and re.search(r"call log", link["text"], re.I):
                calls.append(_call("request_domain_approval", link, reason="May host call logs"))
        if not calls and seen["other_pages_with_links_left"]:
            for other in seen["other_pages_with_links_left"]:
                if not any(o["target"] == other["id"] for o in seen["results_of_last_turn"]):
                    if self._visits(other["id"]) < 2:
                        calls.append(
                            ToolCall(name="list_links", arguments={"page_id": other["id"]})
                        )
                        break
        return calls or [ToolCall(name="finish_collection", arguments={"summary": "done"})]

    def _visits(self, page_id: str) -> int:
        return sum((seen["current_page"] or {}).get("id") == page_id for seen in self.observations)

    @staticmethod
    def _download(link: dict[str, Any], classification: str) -> ToolCall:
        spans = extract_spans(f"{link['text']} {link.get('heading', '')}")
        dates = (
            {"coverage_start": str(spans[0].start), "coverage_end": str(spans[0].end)}
            if spans
            else {}
        )
        return _call("download_document", link, classification=classification, **dates)


class ScriptedModel:
    """Plays back prepared turns. A turn may be an exception, or a function of the observation."""

    def __init__(self, turns: Iterable[Any]) -> None:
        self._turns = iter(turns)
        self.observations: list[dict[str, Any]] = []

    async def decide(self, observation: str) -> Decision:
        self.observations.append(json.loads(observation))
        turn = next(self._turns, [("finish_collection", {"summary": "end of script"})])
        if isinstance(turn, LlmError):
            raise turn
        if callable(turn):
            turn = turn(self.observations[-1])
        calls = [ToolCall(name=name, arguments=arguments) for name, arguments in turn]
        return Decision(calls=calls, input_tokens=10, output_tokens=5)


def _call(name: str, link: dict[str, Any], **arguments: Any) -> ToolCall:
    return ToolCall(name=name, arguments={"link_id": link["id"], **arguments})


def link_id(seen: dict[str, Any], text: str) -> str:
    page = seen["current_page"]
    for link in page["links"] + page["unapproved_external_links"]:
        if text in link["text"]:
            return str(link["id"])
    raise AssertionError(f"no link containing {text!r}")


ALPHAVILLE = {
    "id": "alphaville-pd",
    "name": "Alphaville Police Department",
    "city": "Alphaville",
    "state": "TX",
    "time_zone": "America/Chicago",
    "seed_urls": ["https://police.alphaville.example/records/call-logs"],
    "approved_hosts": ["police.alphaville.example"],
    "third_party_hosts": [
        {
            "host": "files.docuhost.example",
            "linked_from": "https://police.alphaville.example/records/call-logs",
        }
    ],
}
BETATOWN = {
    "id": "betatown-pd",
    "name": "Betatown Police Department",
    "city": "Betatown",
    "state": "OH",
    "seed_urls": ["https://www.betatown.example/police/open-data"],
    "dataset_urls": ["https://data.betatown.example/exports/cfs-current.csv"],
    "approved_hosts": ["www.betatown.example", "data.betatown.example"],
}
GAMMATON = {
    "id": "gammaton-pd",
    "name": "Gammaton Police Department",
    "city": "Gammaton",
    "state": "WA",
    "seed_urls": ["https://gammaton.example/pd/dispatch"],
    "approved_hosts": ["gammaton.example"],
}


def site_replies() -> dict[str, Reply | list[Reply]]:
    alpha = "https://police.alphaville.example"
    beta = "https://data.betatown.example/exports"
    gamma = "https://gammaton.example"
    data = {"content-type": "text/csv"}
    return {
        f"{alpha}/records/call-logs": html((SITES / "alphaville/call-logs.html").read_bytes()),
        f"{alpha}/records/call-logs/2022": html(
            (SITES / "alphaville/archive-2022.html").read_bytes()
        ),
        f"{alpha}/files/call-log-2023-01-05.pdf": pdf("SYN calls Jan 5", '"a5"'),
        f"{alpha}/files/call-log-2023-01-06.pdf": pdf("SYN calls Jan 6"),
        f"{alpha}/files/call-log-2022-12.pdf": pdf("SYN calls Dec 2022"),
        f"{alpha}/files/call-log-2022-11.pdf": pdf("SYN calls Nov 2022"),
        f"{alpha}/files/arrest-log-2023-01-05.pdf": pdf("SYN arrests"),
        "https://files.docuhost.example/alphaville/call-log-2021.pdf": pdf("SYN calls 2021"),
        "https://www.betatown.example/police/open-data": html(
            (SITES / "betatown/open-data.html").read_bytes()
        ),
        f"{beta}/cfs-2020.csv": Reply((SITES / "betatown/cfs-2020.csv").read_bytes(), headers=data),
        f"{beta}/cfs-2019.json": Reply(
            (SITES / "betatown/cfs-2019.json").read_bytes(),
            headers={"content-type": "application/json"},
        ),
        f"{beta}/cfs-2018.xlsx": Reply(
            make_xlsx([["call_id", "note"], ["SYN-1", "=HYPERLINK(1)"], ["SYN-2", -5]]),
            headers={"content-type": "application/octet-stream"},
        ),
        f"{beta}/cfs-current.csv": Reply(
            (SITES / "betatown/cfs-current.csv").read_bytes(), headers=data
        ),
        f"{gamma}/pd/dispatch": html((SITES / "gammaton/dispatch.html").read_bytes()),
        f"{gamma}/moved/call-log-2021-02.pdf": Reply(
            status=302, headers={"location": "https://storage.elsewhere.example/feb.pdf"}
        ),
        f"{gamma}/broken/call-log-2021-01.pdf": Reply(status=500),
        f"{gamma}/denied/call-log-2020-12.pdf": Reply(status=403),
        f"{gamma}/files/call-log-2020-10.pdf": Reply(
            b"MZ\x90\x00 synthetic program", headers={"content-type": "application/pdf"}
        ),
        f"{gamma}/files/call-log-2020-09.pdf": pdf(EICAR_STAND_IN.decode()),
    }


class OfflineCase(unittest.IsolatedAsyncioTestCase):
    """A temporary archive wired to the fake internet through the real gateway application."""

    departments: list[dict[str, Any]] = [ALPHAVILLE, BETATOWN, GAMMATON]
    limits: dict[str, Any] = {}
    llm = LlmConfig(
        provider="anthropic", backend="api", model="fixture-model", max_concurrency=4
    )

    async def asyncSetUp(self) -> None:
        # The default debug mode reports every slow callback, which only adds noise here.
        asyncio.get_running_loop().set_debug(False)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="police-archive-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.archive = self.tmp / "archive"
        self.quarantine = self.tmp / "quarantine"
        self.staging = self.tmp / "staging"
        self.upstream = FakeUpstream(site_replies())
        self.scanner = FixtureScanner()
        self.extractor = FixtureExtractor(self.quarantine, self.staging)
        self.model: Any = RuleModel()
        self.configuration = self.make_configuration()

    def make_configuration(self, **limits: Any) -> Configuration:
        return Configuration(
            settings=Settings.model_validate(
                {
                    "schema_version": 1,
                    "limits": {"min_request_interval_seconds": 0} | self.limits | limits,
                    "hard_limits": {
                        "max_files": 1000, "max_pages": 1000, "min_request_interval_seconds": 0,
                    },
                    "storage": {
                        "archive_dir": str(self.archive),
                        "quarantine_dir": str(self.quarantine),
                        "staging_dir": str(self.staging),
                    },
                }
            ),
            departments=[Department.model_validate(item) for item in self.departments],
        )

    def gateway_client(self) -> GatewayClient:
        core = GatewayCore(self.configuration, self.upstream, HostThrottle(sleep=no_sleep))
        transport = DroppingTransport(create_app(self.configuration, core))
        return GatewayClient(httpx.AsyncClient(transport=transport, base_url="http://gateway:8080"))

    def dependencies(self) -> Dependencies:
        model = RunModel(self.model, self.llm, sleep=no_sleep)
        return Dependencies(
            self.gateway_client(), model, self.scanner, self.extractor, no_sleep
        )
