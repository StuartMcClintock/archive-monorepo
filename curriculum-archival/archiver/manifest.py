"""What happened for one school: the final status, decided by rules, and the manifest that explains it."""
import json

from .archive import inside, write_json

STATUSES = {
    "success": "Relevant materials were archived and nothing failed",
    "partial": "Relevant materials were archived, but something failed or is known to be missing",
    "no_relevant_materials": "The official sites were explored and nothing relevant was found",
    "inaccessible": "No official site could be identified or read, or the materials found could not be retrieved",
    "budget_exhausted": "A limit was reached before exploration finished; anything archived is kept",
    "failed": "The run stopped because of an error",
}
BILLING = {"api": "billed to an API key", "cli": "uses a subscription, and possibly extra credits, depending on the account's settings"}
DOCUMENT_STAGES = ("retrieve", "check", "scan", "store", "extract")


def decide(*, error, budget_limit, documents, document_failures, finished, official_pages, gaps):
    """Return (status, reason). The model reports what it did, but does not choose the status."""
    if error:
        return "failed", error
    if budget_limit:
        return "budget_exhausted", f"limit reached: {budget_limit}"
    if documents:
        if document_failures:
            return "partial", f"{document_failures} document problem(s)"
        if gaps:
            return "partial", "known gaps: " + "; ".join(gaps)
        if not finished:
            return "partial", "the agent stopped without reporting that it had finished"
        return "success", None
    if document_failures:
        return "inaccessible", "materials were found but could not be archived"
    if not official_pages:
        return "inaccessible", "no page on an official site could be read"
    if finished and gaps:  # "nothing found" would claim more than was checked
        return "inaccessible", "could not check: " + "; ".join(gaps)
    if finished:
        return "no_relevant_materials", None
    return "failed", "the agent stopped without reporting a result"


def outcome(state, run_id, finished, gaps, budget_limit=None, error=None):
    documents = state.row("SELECT count(*) AS n FROM run_document JOIN document USING (document_id) WHERE run_id = ? AND relevance != 'rejected'",
                          run_id)["n"]
    pages = state.row("SELECT count(*) AS n FROM visit WHERE run_id = ? AND official = 1 AND outcome = 'ok'", run_id)["n"]
    return decide(error=error, budget_limit=budget_limit, documents=documents, document_failures=len(unresolved(state, run_id)),
                  finished=finished, official_pages=pages, gaps=gaps)


def unresolved(state, run_id):
    """Document failures that a later attempt in the same run did not fix."""
    marks = ", ".join("?" * len(DOCUMENT_STAGES))
    return state.rows(f"""SELECT stage, url, code, detail FROM failure f WHERE run_id = ? AND stage IN ({marks})
        AND (stage = 'extract' OR NOT EXISTS (SELECT 1 FROM run_document d WHERE d.run_id = f.run_id AND d.url = f.url))
        AND NOT (stage = 'extract' AND EXISTS (SELECT 1 FROM run_document d JOIN version v USING (version_id)
                 WHERE d.run_id = f.run_id AND d.url = f.url AND v.extraction_status = 'complete'))
        AND NOT EXISTS (SELECT 1 FROM run_document d JOIN document x USING (document_id)
                 WHERE d.run_id = f.run_id AND d.url = f.url AND x.relevance = 'rejected')
        GROUP BY stage, url, code""", run_id, *DOCUMENT_STAGES)


def build(state, archive, run_id):
    run = state.row("SELECT * FROM run WHERE run_id = ?", run_id)
    school = state.row("SELECT * FROM school WHERE institution_id = ?", run["institution_id"])
    documents = state.rows("""
        SELECT d.document_id, d.title, d.classification, d.relevance, d.relevance_reason, d.applies_to, d.applicability_reason,
               d.academic_year, d.publication_date, d.source_url, d.first_seen, r.outcome, v.version_id, v.file_type, v.bytes, v.sha256,
               v.retrieved_at, v.extraction_status, v.folder, v.original,
               (SELECT count(*) FROM version o WHERE o.document_id = d.document_id) AS versions_held
        FROM run_document r JOIN document d USING (document_id) JOIN version v ON v.version_id = r.version_id
        WHERE r.run_id = ? ORDER BY d.classification, d.title""", run_id)
    for document in documents:
        metadata = json.loads(inside(archive.root, document["folder"], "metadata.json").read_text(encoding="utf-8"))
        document["extraction"] = metadata["extraction"]
        document["virus_scan"] = metadata["virus_scan"]
        document["warnings"] = metadata["file"]["warnings"]
        document["academic_year_basis"] = metadata["description"].get("academic_year_basis")
        document["original_filename"] = metadata["file"]["original_filename"]
    kept = [d for d in documents if d["relevance"] != "rejected"]
    usage = json.loads(run["usage"] or "{}")
    return {
        "manifest_version": 1, "run_id": run_id, "batch_id": run["batch_id"], "institution_id": run["institution_id"],
        "name": school["name"], "folder": school["folder"],
        "status": run["status"], "status_meaning": STATUSES.get(run["status"]), "reason": run["reason"],
        "started_at": run["started_at"], "finished_at": run["finished_at"],
        "agent_summary": run["summary"], "known_gaps": json.loads(run["gaps"] or "[]"),
        "model": {"provider": run["provider"], "backend": run["backend"], "requested": run["model"],
                  "reported": usage.pop("models_reported", []),  # empty if the backend does not say which model answered
                  "effort": run["effort"], "billing": BILLING.get(run["backend"])},
        "usage": usage,
        "websites": state.rows("SELECT url, role, source, evidence FROM website WHERE run_id = ? ORDER BY role, url", run_id),
        "pages_explored": state.rows("SELECT url, final_url, method, official, outcome, title, visited_at FROM visit WHERE run_id = ? ORDER BY visit_id", run_id),
        "documents": documents,
        "document_types": sorted({d["classification"] for d in kept}),
        "academic_years": sorted({d["academic_year"] for d in kept if d["academic_year"]}),
        "not_seen_this_run": state.rows("""SELECT document_id, title, source_url, last_seen FROM document d WHERE institution_id = ? AND relevance != 'rejected'
            AND NOT EXISTS (SELECT 1 FROM run_document r WHERE r.run_id = ? AND r.document_id = d.document_id) ORDER BY title""", run["institution_id"], run_id),
        "unresolved_document_failures": unresolved(state, run_id),
        "failures": state.rows("SELECT stage, url, code, detail, failed_at FROM failure WHERE run_id = ? ORDER BY failure_id", run_id),
        "tool_calls": state.rows("SELECT tool, arguments, outcome, seconds, called_at FROM tool_call WHERE run_id = ? ORDER BY call_id", run_id),
    }


def write(state, archive, run_id):
    manifest = build(state, archive, run_id)
    folder = inside(archive.root, manifest["folder"])
    (folder / "runs").mkdir(exist_ok=True)
    write_json(inside(folder, "runs", f"{run_id}.json"), manifest)
    write_json(folder / "manifest.json", manifest)
    return manifest


def load(state, archive, run_id):
    """The manifest as written when the run finished, not as the database stands now."""
    row = state.row("SELECT s.folder FROM run r JOIN school s USING (institution_id) WHERE r.run_id = ?", run_id)
    path = inside(archive.root, row["folder"], "runs", f"{run_id}.json") if row else None
    return json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else None
