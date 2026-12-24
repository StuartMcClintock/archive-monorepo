"""The agent's tools. Each does one narrow thing, checks its arguments, and spends from the school's budget.

None of them can run commands, choose file paths, or reach a site that the scope rules do not allow.
"""
import hashlib
import heapq
import json
import logging
import os
import time
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import manifest, pages
from .archive import Item, sha256
from .budget import BudgetExceeded, Cancelled
from .fetch import FetchError
from .filecheck import RejectedFile, inspect, privacy_signals
from .logs import log, now, security_event
from .netguard import BlockedURL, canonical, check_url
from .scope import identity_evidence
from .services import ServiceError

TEXT_WINDOW = 6000
Classification = Literal["course_catalog", "program_of_studies", "curriculum_guide", "curriculum_map", "course_description", "syllabus",
                         "instructional_plan", "learning_objectives", "scope_and_sequence", "graduation_requirements",
                         "academic_pathway", "other_curriculum"]
Applies = Literal["this_school", "all_schools_in_organization", "group_including_this_school"]


class ToolError(Exception):
    """Something the model should know about and can react to."""

    def __init__(self, code, message=""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.message = code, message


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class LookUp(Arguments):
    subject: Literal["school", "agency", "supervising_agency"]


class Search(Arguments):
    query: str = Field(min_length=3, max_length=300)


class Confirm(Arguments):
    url: str = Field(max_length=4096)
    role: Literal["school", "district", "governing_organization"]
    evidence: str = Field(min_length=5, max_length=500, description="Why this is the official site")


class Open(Arguments):
    url: str = Field(max_length=4096)
    text_from: int = Field(default=0, ge=0, description="Character position to start reading from, for long pages")


class Render(Arguments):
    url: str = Field(max_length=4096)
    clicks: list[str] = Field(default_factory=list, max_length=4, description="Visible text of buttons, tabs or links to click, in order")


class Survey(Arguments):
    url: str = Field(max_length=4096)
    max_pages: int = Field(default=12, ge=1, le=100)


class FindLinks(Arguments):
    words: str = Field(min_length=2, max_length=200, description="Words to look for in link text, address and section")


class Archive(Arguments):
    url: str = Field(max_length=4096)
    title: str = Field(min_length=3, max_length=200)
    classification: Classification
    relevance: Literal["relevant", "borderline"]
    relevance_reason: str = Field(min_length=5, max_length=500)
    applies_to: Applies
    applicability_reason: str = Field(min_length=5, max_length=500, description="How you know it applies to this school")
    academic_year: Optional[str] = Field(default=None, max_length=20, description="Such as 2026-2027. Omit it unless the source states it")
    publication_date: Optional[str] = Field(default=None, max_length=30, description="Omit it unless the source states it")
    rendered: bool = Field(default=False, description="For web pages whose content appears only in a browser")


class ReadDocument(Arguments):
    document_id: str = Field(max_length=40)
    text_from: int = Field(default=0, ge=0)


class Review(Arguments):
    document_id: str = Field(max_length=40)
    relevance: Literal["relevant", "borderline", "rejected"]
    relevance_reason: str = Field(min_length=5, max_length=500)
    classification: Optional[Classification] = None
    title: Optional[str] = Field(default=None, min_length=3, max_length=200)
    academic_year: Optional[str] = Field(default=None, max_length=20)


class Finish(Arguments):
    summary: str = Field(min_length=20, max_length=3000, description="What was found, where, and what was ruled out")
    known_gaps: list[str] = Field(default_factory=list, max_length=20, description="Materials believed to exist that could not be archived or checked")


class Toolbox:
    def __init__(self, settings, services, school, agencies, run_id, budget, scope, fetcher):
        self.settings, self.services, self.school, self.agencies = settings, services, school, agencies
        self.run_id, self.budget, self.scope, self.fetcher = run_id, budget, scope, fetcher
        self.state, self.archive = services.state, services.archive
        self.links = {}          # canonical URL -> best Link seen
        self.finished = None
        self.quarantine = Path(settings.paths.quarantine) / run_id
        self.tools = {name: (arguments, run, text) for name, arguments, run, text in (
            ("look_up_institution", LookUp, self.look_up, "Read the registry record of this school or the agencies responsible for it."),
            ("web_search", Search, self.web_search, "Search the web, mainly to find an official website that the registry lacks."),
            ("confirm_website", Confirm, self.confirm_website, "Register an official site. It is checked against the registry's name and place. "
             "Only official sites, and files they link to on known hosting platforms, can be archived."),
            ("survey_site", Survey, self.survey_site, "Explore an official site from a starting page, following the links most likely to lead to "
             "curriculum. Returns the best links. A good first step for each site."),
            ("open_page", Open, self.open_page, "Read one web page and its links."),
            ("render_page", Render, self.render_page, "Read a page in a real browser, optionally clicking things. Slower; use it when open_page "
             "shows little text or few links."),
            ("find_links", FindLinks, self.find_links, "Search all links seen so far on every page and sitemap."),
            ("archive_document", Archive, self.archive_document, "Save a file or web page and its text permanently, and return the start of its text "
             "so that you can check it."),
            ("read_document", ReadDocument, self.read_document, "Read more of an archived document's text."),
            ("review_document", Review, self.review_document, "Correct an archived document's description, or reject it if it turned out to be "
             "irrelevant. Nothing is deleted."),
            ("finish", Finish, self.finish, "Report that exploration is complete."))}

    def definitions(self):
        result = []
        for name, (arguments, _, text) in self.tools.items():
            schema = arguments.model_json_schema()
            schema.pop("title", None)
            result.append({"type": "function", "function": {"name": name, "description": text, "parameters": schema}})
        return result

    def call(self, name, arguments) -> str:
        """Run one tool. Always returns JSON text; only budget and cancellation errors escape."""
        self.budget.spend("tool_calls")
        started, outcome = time.monotonic(), "ok"
        try:
            if name not in self.tools:
                raise ToolError("unknown_tool", f"the tools are {', '.join(self.tools)}")
            model, run, _ = self.tools[name]
            result = run(model.model_validate(arguments))
        except (BudgetExceeded, Cancelled):
            outcome = "stopped"
            raise
        except ValidationError as error:
            outcome = "invalid_arguments"
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in error.errors())
            result = {"error": outcome, "detail": problems[:800]}
        except (ToolError, FetchError, ServiceError, RejectedFile) as error:
            outcome = error.code
            result = {"error": outcome, "detail": (getattr(error, "message", "") or getattr(error, "detail", ""))[:500]}
        except BlockedURL as error:
            outcome = "blocked_url"
            security_event("url_blocked", run_id=self.run_id, tool=name, reason=str(error))
            result = {"error": outcome, "detail": str(error)}
        except Exception as error:
            outcome = "internal_error"
            log.log(logging.ERROR, "tool_failed", exc_info=error, extra={"fields": {"run_id": self.run_id, "tool": name}})
            self.state.fail(self.run_id, "tool", "internal_error", detail=f"{name}: {type(error).__name__}")
            result = {"error": outcome, "detail": "the tool failed unexpectedly; try another approach"}
        finally:
            self.state.add("tool_call", run_id=self.run_id, tool=str(name)[:60], arguments=json.dumps(arguments, default=str)[:4000],
                           outcome=outcome, seconds=round(time.monotonic() - started, 2), called_at=now())
        return json.dumps({"result": result, "budget_left": self.budget.remaining()}, ensure_ascii=False, default=str)

    # -------------------------------------------------------------- finding sites
    def look_up(self, args):
        if args.subject == "school":
            record = self.school
        else:
            record = self.agencies.get(args.subject)
        if not record:
            raise ToolError("not_in_registry", "the registry lists no such organization for this school")
        return {k: v for k, v in record.items() if v is not None and k not in ("null_reasons", "record_id", "release_id")}

    def web_search(self, args):
        if not self.services.search:
            raise ToolError("search_unavailable", "no search provider is configured; work from the registry's websites")
        found = []
        for item in self.services.search.search(args.query):
            try:
                url = canonical(item["url"])
            except BlockedURL:
                continue
            self.scope.note_links(None, [url], trusted=False)
            found.append(dict(item, url=url, official=self.scope.is_official(url)))
        return {"results": found, "note": "Results are leads, not evidence. Open a site and confirm it before relying on it."}

    def confirm_website(self, args):
        url = self._viewable(args.url)
        page = self._load(url)
        if page.looks_dynamic:
            page = self._load(url, render=True)
        institution = self.agencies.get("agency") if args.role == "district" else self.school
        if not institution:
            raise ToolError("no_district", "the registry lists no district for this school; use governing_organization")
        matches, evidence = identity_evidence(institution, f"{page.title}\n{page.text}")
        if not matches:
            raise ToolError("not_confirmed", f"this page does not show the name and place of {institution['name']} ({evidence}). "
                            "Try a contact or about page on the same site.")
        site = self._add_site(page.url, args.role, "confirmed", f"{args.evidence} [{evidence}]")
        links = [link.url for link in page.links]
        self.scope.note_links(page.url, links, trusted=True)
        return {"confirmed": site.url, "role": site.role, "covers": site.host + site.path, "evidence": evidence}

    def _add_site(self, url, role, source, evidence):
        try:
            site = self.scope.add_site(url, role, source, evidence)
        except BlockedURL:
            raise
        except ValueError as error:
            raise ToolError("not_confirmed", str(error)) from None
        self.state.add("website", replace=True, run_id=self.run_id, url=site.url, role=role, source=source, evidence=evidence[:1000])
        return site

    # -------------------------------------------------------------- reading pages
    def open_page(self, args):
        return self._describe(self._load(self._viewable(args.url)), args.text_from)

    def render_page(self, args):
        page = self._load(self._viewable(args.url), render=True, clicks=args.clicks)
        return self._describe(page, 0) | {"browser_notes": page.notes}

    def _describe(self, page, start):
        result = {"url": page.url, "title": page.title, "official": self.scope.is_official(page.url),
                  "text": page.text[start:start + TEXT_WINDOW], "links": [link.brief() for link in page.links[:40]], "links_on_page": len(page.links)}
        if len(page.text) > start + TEXT_WINDOW:
            result["continue_from"] = start + TEXT_WINDOW
        if page.looks_dynamic:
            result["hint"] = "This page seems to need a browser. Try render_page."
        if page.has_password:
            result["hint"] = "This page has a sign-in form. Do not try to get past it."
        return result

    def survey_site(self, args):
        start = self._viewable(args.url)
        if not self.scope.is_official(start):
            raise ToolError("not_official", "survey only confirmed official sites")
        listed = self._read_sitemaps(start)
        queue, queued, opened, problems, order = [(0, 0, start)], {start}, [], [], 0
        while queue and len(opened) + len(problems) < min(args.max_pages, self.settings.limits.survey_pages):
            url = heapq.heappop(queue)[2]
            try:
                page = self._load(url)
            except (FetchError, ToolError, ServiceError) as error:
                problems.append({"url": url, "error": error.code})
                continue
            opened.append(page.url)
            for link in page.links:
                if link.score > 0 and link.url not in queued and self.scope.is_official(link.url) and not pages.DOCUMENT.search(urlsplit(link.url).path):
                    queued.add(link.url)
                    order += 1
                    heapq.heappush(queue, (-link.score, order, link.url))
        best = sorted((l for l in self.links.values() if l.score > 0 and self.scope.may_archive(l.url)), key=lambda l: -l.score)
        return {"pages_opened": opened, "problems": problems, "sitemap_addresses": listed, "unopened_leads": len(queue),
                "best_links": [link.brief() for link in best[:60]], "links_found": len(best),
                "note": "Links can lead to pages or files. Use find_links to look through the rest."}

    def _read_sitemaps(self, start):
        """Add addresses from the site's sitemap to the known links. Sites without one are common, so failures are not recorded."""
        waiting, read, listed = list(self.fetcher.sitemaps(start))[:3], 0, 0
        while waiting and read < 6:
            address = waiting.pop(0)
            read += 1
            try:
                if not self.scope.is_official(check_url(address)):
                    continue
                text = self.fetcher.get(address, self.settings.files.max_page_bytes, allow=self.scope.is_official).text
            except (FetchError, BlockedURL):
                continue
            for location in pages.sitemap_locations(text):
                try:
                    url = canonical(location)
                except (BlockedURL, ValueError):
                    continue
                if not self.scope.is_official(url):
                    continue
                if urlsplit(url).path.endswith(".xml"):
                    waiting.append(url)
                else:
                    listed += 1
                    self._remember([pages.Link(url, "", "sitemap", address, pages.score(url))])
                    self.scope.note_links(address, [url], trusted=True)
        return listed

    def find_links(self, args):
        words = args.words.lower().split()
        matches = []
        for link in self.links.values():
            text = f"{link.text} {link.url} {link.section}".lower()
            count = sum(word in text for word in words)
            if count:
                matches.append((count, link.score, link))
        matches.sort(key=lambda m: (-m[0], -m[1]))
        return {"matches": len(matches), "links": [dict(m[2].brief(), found_on=m[2].found_on, can_archive=self.scope.may_archive(m[2].url))
                                                   for m in matches[:50]]}

    def _viewable(self, url):
        url = canonical(url)
        if not self.scope.may_view(url):
            raise ToolError("not_reachable_from_sources", "open only addresses on official sites, or ones that a page or search result has shown you")
        return url

    def _load(self, url, render=False, clicks=()):
        """Load a page, remember its links, and record the visit whether or not it worked."""
        self.budget.spend("pages")
        method, final, title = "browser" if render else "http", None, None
        outcome = "stopped"
        try:
            address = pages.view_address(url)
            if render:
                self.fetcher.check_robots(address)
                answer = self.services.browser.render(address, clicks)
                self.budget.spend("download_bytes", len(answer["html"]))
                final = check_url(answer["final_url"])
                if (answer.get("status") or 200) >= 400:
                    raise FetchError("not_found" if answer["status"] in (404, 410) else "http_error", f"HTTP {answer['status']}")
                markup = answer["html"]
            else:
                reply = self.fetcher.get(address, self.settings.files.max_page_bytes, page_only=True)
                final, markup, answer = reply.final_url, reply.text, {}
            page = pages.parse(markup, final)
            for download in answer.get("downloads") or []:
                try:
                    target = canonical(download)
                    page.links.insert(0, pages.Link(target, "file offered by this page", "", final, pages.score(target) + 3))
                except (BlockedURL, ValueError, TypeError):
                    continue
            title, outcome = page.title, "ok"
            trusted = self.scope.is_official(final) or (self.scope.may_archive(url) and self.scope.is_platform(final))
            self.scope.note_links(final, [link.url for link in page.links], trusted)
            self.scope.note_links(final, [canonical(final)], trusted=trusted)
            self._remember(page.links)
            page.markup, page.notes = markup, answer.get("notes") or []
            return page
        except ValueError as error:
            if isinstance(error, BlockedURL):
                outcome = "blocked_url"
                raise
            outcome = "unreadable_page"
            raise ToolError("unreadable_page", str(error)) from None
        except (FetchError, ServiceError) as error:
            outcome = error.code
            raise
        finally:
            self.state.add("visit", run_id=self.run_id, url=url, final_url=final, method=method, official=int(self.scope.is_official(final or url)),
                           outcome=outcome, title=title, visited_at=now())
            if outcome not in ("ok", "not_found", "not_a_page", "stopped"):
                self.state.fail(self.run_id, "explore", outcome, url=url)

    def _remember(self, links):
        for link in links:
            known = self.links.get(link.url)
            if known is None or link.score > known.score:
                self.links[link.url] = link

    # -------------------------------------------------------------- archiving
    def archive_document(self, args):
        url = canonical(args.url)
        if not self.scope.may_archive(url):
            security_event("archive_refused", run_id=self.run_id, url=url)
            raise ToolError("out_of_scope", "archive only from official sites, or from a known hosting platform that an official page links to. "
                            "Open the official page with the link first, or note this in known_gaps.")
        link = self.links.get(url)
        return self.collect(url, args.model_dump(exclude={"url", "rendered"}), args.rendered, found_on=link.found_on if link else self.scope.trusted.get(url))

    def collect(self, url, description, rendered, found_on=None, stage_prefix=""):
        """Retrieve, check, scan, store and extract one document. The original is kept even if extraction fails."""
        self.quarantine.mkdir(parents=True, exist_ok=True, mode=0o700)
        held = self.quarantine / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.part"
        stage = "retrieve"
        try:
            facts = self._retrieve(url, held, rendered)
            stage = "check"
            info = inspect(held, facts["filename"], self.settings.files)
            text_hash = None
            if info.type == "html":
                text_hash = self._check_page(held, facts, url)
            stage = "scan"
            scan = self._scan(held)
            stage = "store"
            link_text = self.links[url].text if url in self.links else None
            item = Item(path=held, sha256=sha256(held), bytes=held.stat().st_size, file_type=info.type, extension=info.extension,
                        media_type=info.media_type, source_url=url, found_on=found_on, retrieved_at=now(), scan=scan, text_sha256=text_hash,
                        warnings=info.warnings, description=dict(description, link_text=link_text), **facts)
            stored = self.archive.store(self.school, self.run_id, item)
        except (FetchError, ServiceError, RejectedFile, ToolError) as error:
            self.state.fail(self.run_id, stage_prefix or stage, error.code, url=url, detail=getattr(error, "detail", "") or getattr(error, "message", ""))
            raise
        except OSError as error:
            self.state.fail(self.run_id, stage_prefix or stage, "storage_error", url=url, detail=type(error).__name__)
            raise
        finally:
            held.unlink(missing_ok=True)
        if stored.extraction_status not in ("complete", "partial"):
            self.extract(stored, url)
        return self._stored(stored, description)

    def _retrieve(self, url, held, rendered):
        if rendered:
            page = self._load(url, render=True)
            held.write_text(page.markup, encoding="utf-8", errors="replace")
            return {"filename": (urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1] or "index") + ".html", "retrieved_from": url,
                    "final_url": page.url, "redirects": [], "method": "browser", "headers": {}}
        address = pages.download_address(url)
        reply = self.fetcher.get(address, self.settings.files.max_file_bytes, to=held, allow=self.scope.may_redirect)
        return {"filename": reply.filename or "index", "retrieved_from": address, "final_url": reply.final_url, "redirects": reply.redirects,
                "method": "http", "headers": reply.headers}

    def _check_page(self, held, facts, url):
        """Refuse sign-in and viewer pages that arrive in place of the content. Returns a hash of the visible text."""
        if held.stat().st_size > self.settings.files.max_page_bytes:
            raise RejectedFile("too_large", "web page is over the page size limit")
        try:
            page = pages.parse(held.read_bytes(), facts["final_url"])
        except ValueError as error:
            raise RejectedFile("damaged_file", str(error)) from None
        host = urlsplit(facts["final_url"]).hostname or ""
        if host.startswith(("accounts.google.", "login.")) or (page.has_password and len(page.text) < 1500):
            raise RejectedFile("sign_in_required", "the address leads to a sign-in page")
        if facts["retrieved_from"] != url:
            raise RejectedFile("not_downloadable", "the hosting platform answered with a web page instead of the file; it may be private or too large to export")
        if len(page.text) < 200 and facts["method"] == "http":
            raise RejectedFile("needs_browser", "the page has almost no text; try again with rendered = true")
        if len(page.text) < 50:
            raise RejectedFile("empty_page", "the browser showed no text; if the address is a file, try again with rendered = false")
        return hashlib.sha256(page.text.encode()).hexdigest()

    def _scan(self, held):
        try:
            found = self.services.scanner.scan(held)
        except ServiceError as error:
            if self.settings.services.scan_required:
                raise
            return {"status": "not_scanned", "reason": error.code}
        if found:
            infected = Path(self.settings.paths.quarantine) / "infected"
            infected.mkdir(parents=True, exist_ok=True, mode=0o700)
            kept = infected / f"{sha256(held)}.bin"
            os.replace(held, kept)
            kept.chmod(0o400)
            security_event("malware_found", run_id=self.run_id, signature=found, kept_as=kept.name)
            raise RejectedFile("malware", found)
        return {"status": "clean", "scanner": "ClamAV", "scanned_at": now()}

    def extract(self, stored, url):
        self.budget.check()
        try:
            result = self.services.converter.convert(stored.original, stored.file_type)
            if result.get("status") not in ("complete", "partial", "failed", "unsupported"):
                raise ServiceError("service_bad_answer")
        except ServiceError as error:
            result = {"status": "failed", "limitations": [f"converter: {error.code}"]}
        if not isinstance(result.get("markdown"), str):
            result["markdown"] = ""
        privacy = privacy_signals(result["markdown"])
        if privacy:
            security_event("privacy_review_needed", run_id=self.run_id, document_id=stored.document_id, signals=privacy)
        self.archive.write_extraction(stored.version_id, result, privacy)
        stored.extraction_status = result["status"]
        if result["status"] in ("failed", "unsupported"):
            self.state.fail(self.run_id, "extract", f"extraction_{result['status']}", url=url, detail="; ".join(map(str, result.get("limitations") or [])))

    def _stored(self, stored, description):
        text = self.archive.text(stored.version_id)
        answer = {"document_id": stored.document_id, "outcome": stored.outcome, "file_type": stored.file_type,
                  "extraction": stored.extraction_status, "characters": len(text), "text_start": text[:1500],
                  "school_years_in_text": pages.school_years(text)[:5]}
        if description.get("academic_year") and pages.year_basis(description["academic_year"], {"text": text}) == "model_judgment":
            answer["check"] = "The academic year you gave does not appear in the extracted text. Correct it with review_document if you cannot confirm it."
        return answer

    def recheck(self, document):
        """Fetch a document archived in an earlier run again. Failure here means it moved or disappeared, not that this run failed."""
        self.scope.note_links(None, [document["source_url"]], trusted=True)
        description = {k: document[k] for k in ("title", "classification", "relevance", "relevance_reason", "applies_to",
                                                "applicability_reason", "academic_year", "publication_date")}
        origin = self.state.row("SELECT found_on FROM document_url WHERE document_id = ? AND url = ?", document["document_id"], document["source_url"])
        try:
            result = self.collect(document["source_url"], description, bool(document["rendered"]), origin and origin["found_on"], "recheck")
        except (FetchError, ServiceError, RejectedFile, ToolError, BlockedURL, OSError):
            return "not_retrieved"
        if result["outcome"] == "new_version":
            # Schools often replace a file with next year's edition at the same address, so old dates cannot be carried over.
            changes = {"publication_date": None}
            year = description["academic_year"]
            if year and pages.year_basis(year, {"url": document["source_url"]}) == "model_judgment" and result["school_years_in_text"][:1] != [year]:
                changes["academic_year"] = None
            self.state.change("document", "document_id", result["document_id"], **changes)
            self.archive.update_description(self._document(result["document_id"])["version_id"], changes)
        return result["outcome"]

    # -------------------------------------------------------------- archived documents
    def _document(self, document_id):
        found = self.state.row("SELECT d.*, r.version_id FROM document d JOIN run_document r USING (document_id) "
                               "WHERE d.document_id = ? AND d.institution_id = ? AND r.run_id = ?",
                               document_id, self.school["institution_id"], self.run_id)
        if not found:
            raise ToolError("unknown_document", "use a document_id returned by archive_document in this run")
        return found

    def read_document(self, args):
        text = self.archive.text(self._document(args.document_id)["version_id"])
        end = args.text_from + TEXT_WINDOW
        return {"text": text[args.text_from:end], "characters": len(text), **({"continue_from": end} if end < len(text) else {})}

    def review_document(self, args):
        version_id = self._document(args.document_id)["version_id"]
        changes = {k: v for k, v in args.model_dump(exclude={"document_id"}).items() if v is not None}
        self.state.change("document", "document_id", args.document_id, **changes)
        self.archive.update_description(version_id, changes)
        return {"document_id": args.document_id, "updated": sorted(changes)}

    def finish(self, args):
        documents = self.state.row("SELECT count(*) AS n FROM run_document WHERE run_id = ?", self.run_id)["n"]
        explored = self.state.row("SELECT count(*) AS n FROM visit WHERE run_id = ? AND official = 1 AND outcome = 'ok'", self.run_id)["n"]
        if not documents and not manifest.unresolved(self.state, self.run_id) and 0 < explored < 5 and not args.known_gaps:
            raise ToolError("too_early", "fewer than 5 official pages have been read. Look further before reporting that nothing exists, "
                            "or explain in known_gaps what prevents it.")
        self.finished = args
        return {"accepted": True}
