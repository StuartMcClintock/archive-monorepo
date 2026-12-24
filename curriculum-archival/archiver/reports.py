"""A batch report as JSON and as plain HTML pages with no scripts.

Titles, URLs and extracted text come from outside, so every value is escaped, links are limited to http and https,
and each page carries a content security policy that blocks scripts, frames, images and forms.
"""
import html
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from . import manifest
from .archive import inside, slug, write_json, write_text
from .logs import now
from .netguard import BlockedURL, check_url

POLICY = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
STYLE = """body{font:15px/1.5 system-ui,sans-serif;margin:2rem auto;max-width:75rem;padding:0 1rem;color:#1d1d1f;background:#fff}
table{border-collapse:collapse;width:100%;margin:.5rem 0 1.5rem}th,td{text-align:left;vertical-align:top;padding:.4rem .6rem;border-bottom:1px solid #ddd}
th{font-weight:600;background:#f6f6f7}td{overflow-wrap:anywhere}h1{font-size:1.5rem}h2{font-size:1.15rem;margin-top:2rem}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f6f6f7;padding:1rem}.small{color:#5c5c61;font-size:.88em}
.status{font-weight:600}.success{color:#17692f}.partial,.budget_exhausted{color:#8a5300}.failed,.inaccessible{color:#b3261e}"""
# Control characters, and marks that can make text display in a misleading order.
HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
MAX_TEXT = 2_000_000


def esc(value) -> str:
    return "" if value is None else html.escape(HIDDEN.sub("", str(value)), quote=True)


def web_link(url, text=None) -> str:
    try:
        return f'<a href="{esc(check_url(url))}" rel="noopener noreferrer nofollow">{esc(text or url)}</a>'
    except BlockedURL:
        return esc(text or url)


def file_link(path, start, text) -> str:
    return f'<a href="{esc(quote(Path(os.path.relpath(path, start)).as_posix()))}">{esc(text)}</a>'


def page(title, body) -> str:
    return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{POLICY}">'
            f'<meta name="referrer" content="no-referrer"><meta name="viewport" content="width=device-width"><title>{esc(title)}</title>'
            f"<style>{STYLE}</style></head><body><h1>{esc(title)}</h1>\n{body}\n</body></html>\n")


def table(headings, rows) -> str:
    """Cells are HTML that the caller has already escaped."""
    if not rows:
        return '<p class="small">None.</p>'
    head = "".join(f"<th>{esc(h)}</th>" for h in headings)
    return f"<table><tr>{head}</tr>" + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>\n" for row in rows) + "</table>"


def status(value) -> str:
    return f'<span class="status {esc(value)}">{esc((value or "").replace("_", " "))}</span>'


def number(value) -> str:
    return "not reported" if value is None else f"{value:,}"


def cost(m) -> str:
    """Keeps apart what an API key is billed, and what a subscription request would have cost."""
    usage = m["usage"]
    if m["model"]["backend"] == "cli":
        equivalent = usage.get("api_equivalent_usd")
        return "subscription" + ("" if equivalent is None else f" (would be about ${equivalent:,.2f} through the API; not a bill)")
    value = usage.get("estimated_cost_usd")
    return "not available" if value is None else f"about ${value:,.2f}"


# ------------------------------------------------------------------ the batch
def build(state, archive, reports, batch_id, not_started=None) -> Path:
    """Write the report for a batch and return its folder. It can be built again at any time from the saved manifests."""
    batch = state.row("SELECT * FROM batch WHERE batch_id = ?", batch_id)
    if not batch:
        raise LookupError(f"no batch {batch_id}")
    folder = inside(reports, batch_id)
    (folder / "schools").mkdir(parents=True, exist_ok=True)
    (folder / "text").mkdir(exist_ok=True)
    if not_started is None:
        earlier = folder / "report.json"
        not_started = json.loads(earlier.read_text(encoding="utf-8"))["not_started"] if earlier.exists() else []
    found, missing = [], []
    for run in state.rows("SELECT run_id, institution_id, status, reason FROM run WHERE batch_id = ? ORDER BY started_at, run_id", batch_id):
        saved = manifest.load(state, archive, run["run_id"])
        (found if saved else missing).append(saved or run)
    write_json(folder / "report.json", summary(batch, found, missing, not_started))
    for m in found:
        write_text(folder / "schools" / f"{slug(m['run_id'])}.html", school_page(archive, folder, m))
    write_text(folder / "index.html", index_page(batch, found, missing, not_started))
    return folder


def summary(batch, manifests, missing, not_started):
    counts, types = {}, {}
    for m in manifests:
        counts[m["status"]] = counts.get(m["status"], 0) + 1
        for d in _kept(m):
            types[d["classification"]] = types.get(d["classification"], 0) + 1
    costs, tokens = ([m["usage"].get(k) for m in manifests] for k in ("estimated_cost_usd", "tokens"))
    return {
        "report_version": 1, "batch_id": batch["batch_id"], "generated_at": now(), "started_at": batch["started_at"], "finished_at": batch["finished_at"],
        "settings": json.loads(batch["settings"]),
        "totals": {
            "schools": len(manifests) + len(missing) + len(not_started), "by_status": counts,
            "documents": sum(len(_kept(m)) for m in manifests), "documents_by_type": types,
            "new": sum(d["outcome"] == "new" for m in manifests for d in _kept(m)),
            "new_versions": sum(d["outcome"] == "new_version" for m in manifests for d in _kept(m)),
            "failures": sum(len(m["failures"]) for m in manifests),
            # A total that silently left out some schools would be misleading.
            "tokens": sum(tokens) if None not in tokens else None,
            "model_requests": sum(m["usage"].get("model_requests", 0) for m in manifests),
            "model_requests_without_usage": sum(m["usage"].get("model_requests_without_usage", 0) for m in manifests),
            "estimated_cost_usd": round(sum(costs), 4) if costs and None not in costs else None,
        },
        "schools": [{k: m[k] for k in ("institution_id", "name", "run_id", "status", "reason", "folder", "started_at", "finished_at", "document_types",
                                       "academic_years", "usage", "model", "known_gaps")} |
                    {"documents": len(_kept(m)), "failures": len(m["failures"]), "manifest": f"{m['folder']}/runs/{m['run_id']}.json"} for m in manifests],
        "without_manifest": missing, "not_started": not_started,
    }


def _kept(m):
    return [d for d in m["documents"] if d["relevance"] != "rejected"]


def index_page(batch, manifests, missing, not_started):
    rows = [[f'<a href="schools/{slug(m["run_id"])}.html">{esc(m["name"])}</a><br><span class="small">{esc(m["institution_id"])}</span>',
             status(m["status"]) + (f'<br><span class="small">{esc(m["reason"])}</span>' if m["reason"] else ""), len(_kept(m)),
             esc(", ".join(t.replace("_", " ") for t in m["document_types"])), esc(", ".join(m["academic_years"])), len(m["failures"]),
             f"{m['usage'].get('seconds', 0) / 60:.1f} min", number(m["usage"].get("tokens")), esc(cost(m))] for m in manifests]
    body = f'<p class="small">Started {esc(batch["started_at"])}, finished {esc(batch["finished_at"] or "not yet")}. Full data: <a href="report.json">report.json</a></p>'
    body += table(["School", "Status", "Documents", "Types", "School years", "Failures", "Time", "Tokens", "Cost"], rows)
    if missing or not_started:
        body += "<h2>Not completed</h2>" + table(["School", "Status", "Reason"], [
            [esc(r["institution_id"]), status(r["status"]), esc(r["reason"])] for r in [*missing, *not_started]])
    return page(f"Collection report: {batch['batch_id']}", body)


# ------------------------------------------------------------------ one school
def school_page(archive, folder, m):
    here = folder / "schools"
    usage, model = m["usage"], m["model"]
    parts = [f'<p><a href="../index.html">All schools</a></p><p>{status(m["status"])} {esc(m["status_meaning"])}'
             + (f"<br>Reason: {esc(m['reason'])}" if m["reason"] else "") + "</p>",
             f'<p class="small">{esc(m["institution_id"])} · {esc(m["started_at"])} to {esc(m["finished_at"])} · {usage.get("seconds", 0) / 60:.1f} min · '
             f'{usage.get("tool_calls", 0)} tool calls<br>'
             f'Model: {esc(model["provider"])} / {esc(model["backend"])}, {esc(model["requested"])} '
             f'(answered by: {esc(", ".join(model["reported"]) or "not reported")}), effort {esc(model["effort"] or "not set")}<br>'
             f'{usage.get("model_requests", 0)} model requests, {usage.get("model_requests_failed", 0)} failed, {usage.get("model_retries", 0)} retries, '
             f'{number(usage.get("tokens"))} tokens ({usage.get("model_requests_without_usage", 0)} requests did not report usage) · '
             f'cost: {esc(cost(m))}<br>Folder: {esc(m["folder"])}</p>']
    if m["agent_summary"]:
        parts.append(f"<h2>Agent's summary</h2><p>{esc(m['agent_summary'])}</p>")
    if m["known_gaps"]:
        parts.append("<h2>Known gaps</h2><ul>" + "".join(f"<li>{esc(g)}</li>" for g in m["known_gaps"]) + "</ul>")
    parts.append("<h2>Documents</h2>" + table(
        ["Document", "Type", "School year", "Applies to", "Result", "Extraction", "Source"], [_document_row(archive, folder, here, d) for d in m["documents"]]))
    parts.append("<h2>Archived before, not retrieved this time</h2>" + table(
        ["Document", "Last seen", "Source"], [[esc(d["title"]), esc(d["last_seen"]), web_link(d["source_url"])] for d in m["not_seen_this_run"]]))
    parts.append("<h2>Official websites</h2>" + table(
        ["Site", "Role", "How it was identified"], [[web_link(w["url"]), esc(w["role"]), esc(f"{w['source']}: {w['evidence']}")] for w in m["websites"]]))
    parts.append("<h2>Failures</h2>" + table(
        ["Stage", "Problem", "Detail", "Address"], [[esc(f["stage"]), esc(f["code"]), esc(f["detail"]), web_link(f["url"]) if f["url"] else ""] for f in m["failures"]]))
    parts.append("<h2>Pages explored</h2>" + table(
        ["Page", "Method", "Official", "Result"], [[web_link(v["url"], v["title"] or v["url"]), esc(v["method"]), "yes" if v["official"] else "no", esc(v["outcome"])]
                                                    for v in m["pages_explored"]]))
    return page(m["name"], "\n".join(parts))


def _document_row(archive, folder, here, d):
    version = inside(archive.root, d["folder"])
    original = inside(version, "original", d["original"])
    links = []
    if (version / "content.md").exists():
        name = f"{slug(d['version_id'])}.html"
        text = (version / "content.md").read_text(encoding="utf-8")
        cut = '<p class="small">Only the beginning is shown. The full text is in content.md.</p>' if len(text) > MAX_TEXT else ""
        write_text(folder / "text" / name, page(d["title"], f'<p class="small">Extracted text, shown as is. Source: {web_link(d["source_url"])}</p>{cut}<pre>{esc(text[:MAX_TEXT])}</pre>'))
        links.append(f'<a href="../text/{name}">extracted text</a>')
    if d["warnings"]:
        links.append("original not linked: " + esc("; ".join(d["warnings"])))
    else:
        links.append(file_link(original, here, f"original ({d['file_type']}, {d['bytes']:,} bytes)"))
    links.append(file_link(version / "metadata.json", here, "metadata"))
    extraction = d["extraction"]
    notes = [*(extraction.get("limitations") or []), *(f"PRIVACY REVIEW NEEDED: {p}" for p in extraction.get("privacy_review_needed") or [])]
    basis = (d["academic_year_basis"] or "").replace("_", " ")
    return [f"{esc(d['title'])}<br><span class=\"small\">{' · '.join(links)}</span>",
            esc(d["classification"].replace("_", " ")) + f'<br><span class="small">{esc(d["relevance"])}: {esc(d["relevance_reason"])}</span>',
            esc(d["academic_year"] or "not stated") + (f'<br><span class="small">from {esc(basis)}</span>' if d["academic_year"] else ""),
            esc(d["applies_to"].replace("_", " ")) + f'<br><span class="small">{esc(d["applicability_reason"])}</span>',
            esc(d["outcome"].replace("_", " ")) + f'<br><span class="small">{d["versions_held"]} version(s) held</span>',
            esc(d["extraction_status"]) + "".join(f'<br><span class="small">{esc(n)}</span>' for n in notes), web_link(d["source_url"])]
