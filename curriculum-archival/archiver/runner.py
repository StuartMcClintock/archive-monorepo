"""Collect schools: one independent job per school, several at a time."""
import concurrent.futures
import json
import logging
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from registry.query import Registry

from . import manifest
from .agent import run_agent
from .archive import Archive, inside
from .budget import Budget, BudgetExceeded, Cancelled
from .config import secret
from .fetch import FetchError, Fetcher
from .filecheck import privacy_signals
from .llm.contract import LLMError
from .logs import event, log, now
from .netguard import BlockedURL
from .scope import Scope, identity_evidence
from .services import Browser, Converter, Scanner, ServiceError, build_search
from .state import AlreadyRunning, State, new_id
from .tools import Toolbox, ToolError

SCHOOLS = ("public_school", "private_school")
GRACE_SECONDS = 1800  # one slow conversion can outlast the time limit, as can one model request


@dataclass
class Services:
    state: State
    archive: Archive
    browser: Any
    converter: Any
    scanner: Any
    search: Any
    make_fetcher: Callable[[Budget], Fetcher]
    model: Any = None       # an llm.client.Client, shared by all schools; None for commands that use no model
    cancel: threading.Event = field(default_factory=threading.Event)


def build_services(settings, model=None) -> Services:
    state = State(settings.paths.state)
    return Services(
        state=state, archive=Archive(settings.paths.archive, state),
        browser=Browser(settings.services), converter=Converter(settings.services), scanner=Scanner(settings.services),
        search=build_search(settings, secret("BRAVE_API_KEY")),
        make_fetcher=lambda budget: Fetcher(settings.network, budget), model=model)


def look_up(registry_path, identifier):
    """The registry record for one school, and the agencies responsible for it."""
    with Registry(str(registry_path)) as registry:
        school = registry.get(identifier)
        if school["kind"] not in SCHOOLS:
            raise ValueError(f"{identifier} is {school['name']}, which is not a school. Collection is by school; "
                             f"list a district's schools with: python -m registry schools {identifier}")
        agencies = {}
        if school["agency_id"]:
            agencies["agency"] = agency = registry.get(school["agency_id"])
            for link in registry.relationships(school["agency_id"]):
                if link["type"] == "component_of" and link["subject_id"] == school["agency_id"] and link["release_id"] == agency["release_id"]:
                    agencies["supervising_agency"] = registry.get(link["object_id"])
        return school, agencies


# ------------------------------------------------------------------ one school
def collect_school(settings, services, batch_id, identifier) -> dict:
    """Run one school from start to finish and return its manifest. Errors end this school only."""
    school, agencies = look_up(settings.paths.registry, identifier)
    state, llm, limits = services.state, settings.llm, settings.limits
    run_id = state.start_run(batch_id, school["institution_id"], llm, limits.seconds + GRACE_SECONDS + llm.timeout_seconds)
    budget = Budget(limits, cancel=services.cancel)
    stopped_by = error = fetcher = toolbox = None
    event("school_started", run_id=run_id, institution_id=school["institution_id"], school=school["name"])
    try:
        services.archive.describe_school(school, agencies)
        fetcher = services.make_fetcher(budget)
        toolbox = Toolbox(settings, services, school, agencies, run_id, budget, Scope(settings.network), fetcher)
        rechecked = prepare(toolbox)
        stopped_by = run_agent(services.model, toolbox, budget, limits, assignment(toolbox, rechecked))
    except BudgetExceeded as stop:
        stopped_by = stop.limit
    except Cancelled:
        error = "cancelled by the operator"
    except LLMError as problem:
        error, budget.model_error = f"model: {problem}", problem.category
        event("model_failed", logging.ERROR, run_id=run_id, category=problem.category, detail=problem.detail)
        state.fail(run_id, "model", problem.category, detail=problem.detail)
    except Exception as problem:
        error = f"{type(problem).__name__}"
        log.log(logging.ERROR, "school_failed", exc_info=problem, extra={"fields": {"run_id": run_id}})
        state.fail(run_id, "run", "execution_error", detail=error)
    finally:
        if fetcher:
            fetcher.close()
        shutil.rmtree(Path(settings.paths.quarantine) / run_id, ignore_errors=True)
    finished = toolbox.finished if toolbox else None
    gaps = finished.known_gaps if finished else []
    status, reason = manifest.outcome(state, run_id, finished is not None, gaps, stopped_by, error)
    state.finish_run(run_id, status=status, reason=reason, usage=json.dumps(budget.report()), gaps=json.dumps(gaps),
                     summary=finished.summary if finished else None)
    services.archive.school_folder(school)
    result = manifest.write(state, services.archive, run_id)
    event("school_finished", run_id=run_id, status=status, reason=reason, documents=len(result["documents"]), seconds=round(budget.seconds))
    return result


def prepare(toolbox):
    """Before the model starts: register the sites the registry knows, and look again at documents from earlier runs."""
    school, agency, above = toolbox.school, toolbox.agencies.get("agency"), toolbox.agencies.get("supervising_agency")
    for institution, role in ((school, "school"), (agency, "district"), (above, "district")):
        if institution and institution.get("website"):
            _add_registry_site(toolbox, institution, role)
    known = toolbox.state.rows("SELECT * FROM document WHERE institution_id = ? AND relevance != 'rejected' ORDER BY first_seen", school["institution_id"])
    return [{"document_id": d["document_id"], "title": d["title"], "classification": d["classification"], "url": d["source_url"],
             "result": toolbox.recheck(d)} for d in known]


def _add_registry_site(toolbox, institution, role):
    url = institution["website"] if "://" in institution["website"] else "http://" + institution["website"]
    evidence = f"listed for {institution['name']} in the NCES directory for {institution['school_year']}"
    try:
        site = toolbox._add_site(url, role, "registry", evidence)
        page = toolbox._load(site.url)
    except (BlockedURL, ToolError, FetchError, ServiceError) as error:
        event("registry_site_problem", run_id=toolbox.run_id, url=url, problem=str(error))
        return
    if toolbox.scope.is_official(page.url):
        return
    # The listed address now leads to another domain. It may be the new site, or an expired domain with a new owner.
    matches, found = identity_evidence(institution, f"{page.title}\n{page.text}")
    if matches:
        try:
            toolbox._add_site(page.url, role, "redirect", f"{evidence}, which now redirects here [{found}]")
            toolbox.scope.note_links(page.url, [link.url for link in page.links], trusted=True)
        except (BlockedURL, ToolError):
            pass


def assignment(toolbox, rechecked):
    school, agency = toolbox.school, toolbox.agencies.get("agency")
    facts = {
        "school": {k: school[k] for k in ("institution_id", "nces_id", "kind", "name", "city", "location_state", "zip", "level", "lowest_grade",
                                          "highest_grade", "type", "is_charter", "website", "school_year") if school.get(k) is not None},
        "administered_by": {k: agency[k] for k in ("name", "type", "website") if agency.get(k) is not None} if agency else None,
        "official_sites": [{"url": s.url, "role": s.role} for s in toolbox.scope.sites],
        "web_search_available": toolbox.services.search is not None,
        "already_archived": rechecked,
    }
    text = "Collect the curriculum materials for this school.\n\n" + json.dumps(facts, indent=1, ensure_ascii=False)
    if rechecked:
        text += ("\n\nThe items under already_archived were just fetched again automatically, so do not archive the same addresses again. "
                 "For each one marked new_version, use read_document and then review_document to bring its title, school year and relevance up to date. "
                 "Then look for new materials, and for replacements of any marked not_retrieved.")
    return text


# ------------------------------------------------------------------ many schools
def collect(settings, services, identifiers) -> tuple:
    """Collect schools with a pool of workers. Returns the batch id and one result per school, in order."""
    batch_id = new_id("batch")
    services.state.add("batch", batch_id=batch_id, started_at=now(), settings=settings.model_dump_json())

    def job(identifier):
        try:
            if services.model.halted:  # no request can succeed any more, so do not start another school
                raise ValueError(f"not started, because the model cannot be used. {services.model.halted}")
            return collect_school(settings, services, batch_id, identifier)
        except (AlreadyRunning, LookupError, ValueError, OSError) as error:
            event("school_not_started", logging.ERROR, school=identifier, problem=str(error))
            return {"institution_id": identifier, "name": identifier, "status": "failed", "reason": str(error), "run_id": None}
        except Exception as error:  # one school's trouble must never end the others
            log.log(logging.ERROR, "school_failed", exc_info=error, extra={"fields": {"school": identifier}})
            return {"institution_id": identifier, "name": identifier, "status": "failed", "reason": type(error).__name__, "run_id": None}
        finally:
            services.state.close()

    with concurrent.futures.ThreadPoolExecutor(settings.workers.concurrency, thread_name_prefix="school") as pool:
        jobs = [pool.submit(job, identifier) for identifier in dict.fromkeys(identifiers)]
        try:
            results = [j.result() for j in jobs]
        except KeyboardInterrupt:
            event("stopping", logging.WARNING, note="finishing the current step for each school")
            services.cancel.set()
            for j in jobs:
                j.cancel()
            results = [j.result() for j in jobs if not j.cancelled()]
    services.state.change("batch", "batch_id", batch_id, finished_at=now())
    return batch_id, results


# ------------------------------------------------------------------ extracting again
def reprocess(settings, services, identifier):
    """Extract every archived original of one school again, for example after upgrading a tool. Nothing is downloaded."""
    school, agencies = look_up(settings.paths.registry, identifier)
    versions = services.state.rows("""SELECT v.*, d.source_url, d.folder AS document_folder FROM version v JOIN document d USING (document_id)
        WHERE d.institution_id = ? ORDER BY v.retrieved_at""", school["institution_id"])
    results = []
    for version in versions:
        folder = inside(services.archive.root, version["folder"])
        try:
            answer = services.converter.convert(inside(folder, "original", version["original"]), version["file_type"])
        except ServiceError as error:
            answer = {"status": "failed", "limitations": [f"converter: {error.code}"]}
        services.archive.write_extraction(version["version_id"], answer, privacy_signals(answer.get("markdown") or ""))
        results.append({"document": version["document_folder"], "version_id": version["version_id"], "extraction": answer["status"]})
    return results
