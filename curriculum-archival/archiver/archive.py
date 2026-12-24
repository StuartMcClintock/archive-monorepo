"""The archive folder: readable names, original files kept untouched, and one folder per version of a document.

    TX/public/austin-h-s__nces-sch-4800294/
      school.json, manifest.json, runs/<run>.json
      documents/course-catalog__2026-27-course-guide__1a2b3c4d5e/
        document.json
        versions/20261223T120000Z__9f8e7d6c/
          original/…  metadata.json  content.md  content.json
"""
import hashlib
import json
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import __version__
from .logs import now
from .pages import year_basis
from .state import new_id

METADATA_VERSION = 1


def slug(text, limit=60):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:limit].strip("-") or "unnamed"


def safe_filename(name, extension):
    """A plain file name with the extension its contents call for. The name given by the site is kept in the metadata.

    Web pages get a second extension, .txt, so that opening one from the archive shows its source instead of running it.
    """
    stem = re.split(r"[/\\]", name or "")[-1]
    stem = re.sub(r"(\.[A-Za-z0-9]{1,5})+$", "", stem)
    return slug(stem, 80) + (".html.txt" if extension == ".html" else extension)


def inside(root, *parts) -> Path:
    """Join a path and confirm that it stays within root, following any links."""
    root = Path(root).resolve()
    path = root.joinpath(*parts).resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"path leaves {root}")
    return path


def write_text(path, text):
    """Write completely or not at all."""
    partial = path.with_name(path.name + ".partial")
    partial.write_text(text, encoding="utf-8", errors="replace")
    os.replace(partial, path)


def write_json(path, value):
    write_text(path, json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n")


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def classification_folder(school):
    if school["kind"] == "private_school":
        return {1: "private-religious", 0: "private-nonsectarian"}.get(school.get("is_religious"), "private")
    return "charter" if school.get("is_charter") == 1 else "public"


@dataclass
class Item:
    """A checked file in quarantine, with everything known about where it came from."""
    path: Path
    sha256: str
    bytes: int
    file_type: str
    extension: str
    media_type: str
    filename: str
    source_url: str
    retrieved_from: str
    final_url: str
    redirects: list
    found_on: Optional[str]
    method: str
    headers: dict
    retrieved_at: str
    scan: dict
    description: dict                 # title, classification, relevance, applicability, dates
    text_sha256: Optional[str] = None
    warnings: list = field(default_factory=list)


@dataclass
class Stored:
    document_id: str
    version_id: str
    outcome: str                      # new | new_version | unchanged
    folder: Path
    original: Path
    file_type: str
    extraction_status: str


def _note_date_basis(metadata, text):
    """Record where each date was actually seen, so that a guess is never mistaken for a fact from the source."""
    description = metadata["description"]
    sources = {"source_url": metadata["source"]["url"], "filename": metadata["file"]["original_filename"],
               "link_text": description.get("link_text"), "document_text": text}
    for name in ("academic_year", "publication_date"):
        description[name + "_basis"] = year_basis(description.get(name), sources)


DESCRIPTION = ("title", "classification", "relevance", "relevance_reason", "applies_to", "applicability_reason", "academic_year", "publication_date")


class Archive:
    def __init__(self, root, state):
        self.root, self.state = Path(root), state
        self.root.mkdir(parents=True, exist_ok=True)

    def school_folder(self, school) -> Path:
        """A school keeps its first folder even if it is later renamed or reclassified."""
        known = self.state.row("SELECT folder FROM school WHERE institution_id = ?", school["institution_id"])
        if known:
            return inside(self.root, known["folder"])
        folder = "/".join([slug(school.get("location_state") or school.get("state") or "unknown").upper(), classification_folder(school),
                           f"{slug(school['name'])}__{slug(school['institution_id'])}"])
        path = inside(self.root, folder)
        path.mkdir(parents=True, exist_ok=True)
        self.state.add("school", institution_id=school["institution_id"], name=school["name"], folder=folder, created_at=now())
        return path

    def describe_school(self, school, agencies):
        write_json(self.school_folder(school) / "school.json", {"recorded_at": now(), "school": school, "agencies": agencies})

    # -------------------------------------------------------------- documents
    def store(self, school, run_id, item: Item) -> Stored:
        institution_id = school["institution_id"]
        document = self.state.row("SELECT * FROM document WHERE institution_id = ? AND source_url = ?", institution_id, item.source_url) \
            or self.state.row("SELECT d.* FROM document d JOIN version v USING (document_id) WHERE d.institution_id = ? AND v.sha256 = ?",
                              institution_id, item.sha256)
        fresh = document is None
        if fresh:
            document = self._new_document(school, item)
        else:
            self.state.change("document", "document_id", document["document_id"], last_seen=item.retrieved_at,
                              **{k: item.description[k] for k in DESCRIPTION if item.description.get(k) is not None})
        document_id = document["document_id"]
        self.state.add("document_url", replace=True, document_id=document_id, url=item.source_url, found_on=item.found_on)
        version = self.state.row("SELECT * FROM version WHERE document_id = ? AND (sha256 = ? OR (text_sha256 IS NOT NULL AND text_sha256 = ?)) "
                                 "ORDER BY retrieved_at DESC", document_id, item.sha256, item.text_sha256)
        outcome = "unchanged" if version else "new" if fresh else "new_version"
        if not version:
            version = self._new_version(school, run_id, document, item)
        earlier = self.state.row("SELECT version_id, outcome FROM run_document WHERE run_id = ? AND document_id = ?", run_id, document_id)
        if earlier and earlier["version_id"] == version["version_id"]:
            outcome = earlier["outcome"]  # archived twice in one run: it is still new
        self.state.add("run_document", replace=True, run_id=run_id, document_id=document_id, version_id=version["version_id"],
                       url=item.source_url, outcome=outcome)
        self.write_document_record(document_id)
        folder = inside(self.root, version["folder"])
        return Stored(document_id, version["version_id"], outcome, folder, inside(folder, "original", version["original"]),
                      version["file_type"], version["extraction_status"])

    def _new_document(self, school, item):
        d = item.description
        short = hashlib.sha256(f"{school['institution_id']}|{item.source_url}".encode()).hexdigest()[:10]
        base = self.school_folder(school)
        folder = inside(base, "documents", f"{slug(d['classification'])}__{slug(d['title'])}__{short}")
        folder.mkdir(parents=True, exist_ok=True)
        self.state.add("document", document_id=f"doc-{short}", institution_id=school["institution_id"], source_url=item.source_url,
                       folder=str(folder.relative_to(self.root.resolve())), rendered=int(item.method == "browser"),
                       first_seen=item.retrieved_at, last_seen=item.retrieved_at, **{k: d.get(k) for k in DESCRIPTION})
        return self.state.row("SELECT * FROM document WHERE document_id = ?", f"doc-{short}")

    def _new_version(self, school, run_id, document, item):
        stamp = re.sub(r"[-:]", "", item.retrieved_at)
        versions = inside(self.root, document["folder"], "versions")
        final = inside(versions, f"{stamp}__{item.sha256[:8]}")
        partial = inside(versions, f".partial-{stamp}-{item.sha256[:8]}")
        shutil.rmtree(partial, ignore_errors=True)
        (partial / "original").mkdir(parents=True)
        original = safe_filename(item.filename, item.extension)
        copy = partial / "original" / original
        shutil.copyfile(item.path, copy)
        if sha256(copy) != item.sha256:
            raise OSError("the archived copy does not match the retrieved file")
        copy.chmod(0o444)
        version_id = new_id("ver")
        metadata = {
            "metadata_version": METADATA_VERSION, "version_id": version_id, "document_id": document["document_id"], "run_id": run_id,
            "institution": {"institution_id": school["institution_id"], "nces_id": school["nces_id"], "name": school["name"],
                            "registry_school_year": school["school_year"]},
            "source": {"url": item.source_url, "found_on": item.found_on, "retrieved_from": item.retrieved_from, "final_url": item.final_url,
                       "redirects": item.redirects, "method": item.method, "headers": item.headers, "retrieved_at": item.retrieved_at,
                       "collector": f"curriculum-archiver {__version__}"},
            "file": {"original_filename": item.filename, "stored_as": f"original/{original}", "type": item.file_type,
                     "media_type": item.media_type, "bytes": item.bytes, "sha256": item.sha256, "warnings": item.warnings},
            "description": item.description, "virus_scan": item.scan,
            "extraction": {"status": "pending"}, "extraction_history": []}
        _note_date_basis(metadata, "")
        write_json(partial / "metadata.json", metadata)
        os.replace(partial, final)
        self.state.add("version", version_id=version_id, document_id=document["document_id"], run_id=run_id, sha256=item.sha256,
                       text_sha256=item.text_sha256, folder=str(final.relative_to(self.root.resolve())), original=original,
                       file_type=item.file_type, bytes=item.bytes, retrieved_at=item.retrieved_at, extraction_status="pending")
        return self.state.row("SELECT * FROM version WHERE version_id = ?", version_id)

    def write_document_record(self, document_id):
        document = self.state.row("SELECT * FROM document WHERE document_id = ?", document_id)
        document["urls"] = self.state.rows("SELECT url, found_on FROM document_url WHERE document_id = ? ORDER BY url", document_id)
        document["versions"] = self.state.rows("SELECT version_id, sha256, file_type, bytes, retrieved_at, extraction_status, folder FROM version "
                                               "WHERE document_id = ? ORDER BY retrieved_at", document_id)
        write_json(inside(self.root, document["folder"], "document.json"), document)

    # -------------------------------------------------------------- extracted content
    def write_extraction(self, version_id, result, privacy=()):
        """Save extracted text beside the original. A failed attempt never replaces an earlier good one."""
        version = self.state.row("SELECT * FROM version WHERE version_id = ?", version_id)
        folder = inside(self.root, version["folder"])
        metadata = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        attempt = {"status": result["status"], "tool": result.get("tool"), "tool_version": result.get("tool_version"),
                   "extracted_at": now(), "limitations": list(result.get("limitations") or []), "pages": result.get("pages"),
                   "privacy_review_needed": list(privacy)}
        kept_earlier = result["status"] in ("failed", "unsupported") and version["extraction_status"] in ("complete", "partial")
        if not kept_earlier:
            if result.get("markdown"):
                write_text(folder / "content.md", result["markdown"])
            if result["status"] in ("complete", "partial"):
                write_json(folder / "content.json", {"version_id": version_id, "source_url": metadata["source"]["url"],
                                                     "sha256": version["sha256"], "extraction": attempt, "document": result.get("document")})
            metadata["extraction"] = attempt
            self.state.change("version", "version_id", version_id, extraction_status=result["status"])
        metadata["extraction_history"].append(attempt)
        _note_date_basis(metadata, self.text(version_id))
        write_json(folder / "metadata.json", metadata)
        self.write_document_record(version["document_id"])

    def update_description(self, version_id, changes):
        version = self.state.row("SELECT * FROM version WHERE version_id = ?", version_id)
        path = inside(self.root, version["folder"], "metadata.json")
        metadata = json.loads(path.read_text(encoding="utf-8"))
        metadata["description"].update(changes)
        _note_date_basis(metadata, self.text(version_id))
        write_json(path, metadata)
        self.write_document_record(version["document_id"])

    def text(self, version_id):
        version = self.state.row("SELECT folder FROM version WHERE version_id = ?", version_id)
        path = inside(self.root, version["folder"], "content.md")
        return path.read_text(encoding="utf-8") if path.exists() else ""
