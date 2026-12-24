"""Measure collection quality against answers prepared by a person. See docs/EVALUATION.md."""
import random
import re
import statistics
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from . import manifest
from .netguard import BlockedURL, canonical
from .tools import Classification

STRATA = {  # each school is drawn for the first group that picks it, so none appears twice
    "public_high": "kind = 'public_school' AND is_charter IS NOT 1 AND offers_12 = 1 AND website IS NOT NULL",
    "public_middle": "kind = 'public_school' AND is_charter IS NOT 1 AND offers_07 = 1 AND offers_12 = 0 AND website IS NOT NULL",
    "public_elementary": "kind = 'public_school' AND is_charter IS NOT 1 AND offers_03 = 1 AND offers_07 = 0 AND website IS NOT NULL",
    "charter": "is_charter = 1",
    "public_without_website": "kind = 'public_school' AND website IS NULL",
    "private": "kind = 'private_school'",
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Material(Strict):
    """One item a person found on the school's or district's sites."""
    title: str
    urls: list[str] = Field(min_length=1)          # any address that leads to it
    classification: Classification
    phrases: list[str] = []                        # short passages, from different parts, that extraction should contain


class Judgment(Strict):
    """A person's opinion of one archived document."""
    relevant: bool
    note: str = ""


class SchoolAnswers(Strict):
    institution_id: str
    name: str = ""
    stratum: str = "other"
    reviewed_on: Optional[str] = None              # leave empty until the review is done
    materials: list[Material] = []
    judgments: dict[str, Judgment] = {}            # document_id -> judgment, added after collection
    manual_interventions: int = Field(default=0, ge=0)


class Answers(Strict):
    seed: Optional[int] = None
    schools: list[SchoolAnswers]


def sample(registry, per_stratum, seed) -> Answers:
    """Choose schools at random within each group. The same seed and registry give the same schools."""
    chooser, chosen = random.Random(seed), {}
    for stratum, condition in STRATA.items():
        rows = [r for r in registry.sql(f"SELECT institution_id, name FROM institutions WHERE is_operating = 1 AND {condition} ORDER BY institution_id")
                if r["institution_id"] not in chosen]
        for row in chooser.sample(rows, min(per_stratum, len(rows))):
            chosen[row["institution_id"]] = SchoolAnswers(institution_id=row["institution_id"], name=row["name"], stratum=stratum)
    return Answers(seed=seed, schools=list(chosen.values()))


def _same_text(text):
    return " ".join(re.findall(r"\w+", text.lower()))


def _address(url):
    try:
        return re.sub(r"^https?://(www\.)?", "", canonical(url)).rstrip("/")
    except BlockedURL:
        return url


def examine(state, archive, answers: SchoolAnswers) -> dict:
    """Compare a school's most recent finished run with the prepared answers."""
    result = {"institution_id": answers.institution_id, "name": answers.name, "stratum": answers.stratum}
    run = state.row("SELECT run_id FROM run WHERE institution_id = ? AND status != 'running' ORDER BY started_at DESC, run_id DESC LIMIT 1", answers.institution_id)
    m = manifest.load(state, archive, run["run_id"]) if run else None
    if not answers.reviewed_on or not m:
        return result | {"evaluated": False, "why": "not collected" if answers.reviewed_on else "not reviewed by a person yet"}
    documents = [d for d in m["documents"] if d["relevance"] != "rejected"]
    by_address = {}
    for d in documents:
        for row in state.rows("SELECT url FROM document_url WHERE document_id = ?", d["document_id"]):
            by_address[_address(row["url"])] = d
    found, missed, right_class, phrases_found, phrases = [], [], 0, 0, 0
    for material in answers.materials:
        d = next((by_address[_address(u)] for u in material.urls if _address(u) in by_address), None)
        if not d:
            missed.append(material.title)
            continue
        found.append(material.title)
        right_class += d["classification"] == material.classification
        text = _same_text(archive.text(d["version_id"]))
        phrases += len(material.phrases)
        phrases_found += sum(_same_text(p) in text for p in material.phrases)
    judged = [answers.judgments[d["document_id"]].relevant for d in documents if d["document_id"] in answers.judgments]
    if answers.materials:
        succeeded = m["status"] in ("success", "partial") and bool(found)
    else:
        succeeded = m["status"] == "no_relevant_materials"
    return result | {
        "evaluated": True, "run_id": m["run_id"], "status": m["status"], "succeeded": succeeded,
        "materials": len(answers.materials), "found": len(found), "missed": missed, "right_classification": right_class,
        "archived": len(documents), "judged": len(judged), "judged_relevant": sum(judged),
        "phrases": phrases, "phrases_found": phrases_found, "seconds": m["usage"].get("seconds"),
        "cost_usd": m["usage"].get("estimated_cost_usd"), "tokens": m["usage"].get("tokens"), "manual_interventions": answers.manual_interventions}


def _rate(part, whole):
    return {"value": round(part / whole, 3) if whole else None, "count": part, "of": whole}


def score(rows) -> dict:
    rows = [r for r in rows if r["evaluated"]]

    def total(name):
        return sum(r[name] for r in rows)

    costs, seconds = [r["cost_usd"] for r in rows], [r["seconds"] for r in rows if r["seconds"] is not None]
    return {
        "schools": len(rows),
        "discovery_recall": _rate(total("found"), total("materials")),
        "precision": _rate(total("judged_relevant"), total("judged")),
        "judgments_missing": total("archived") - total("judged"),
        "classification_accuracy": _rate(total("right_classification"), total("found")),
        "extraction_completeness": _rate(total("phrases_found"), total("phrases")),
        "collection_success_rate": _rate(sum(r["succeeded"] for r in rows), len(rows)),
        "median_seconds": statistics.median(seconds) if seconds else None,
        "manual_interventions_per_school": round(total("manual_interventions") / len(rows), 2) if rows else None,
        "mean_cost_usd": round(sum(costs) / len(costs), 4) if costs and None not in costs else None,
    }


def evaluate(state, archive, answers: Answers) -> dict:
    rows = [examine(state, archive, s) for s in answers.schools]
    strata = dict.fromkeys(r["stratum"] for r in rows)
    return {"overall": score(rows), "by_stratum": {s: score([r for r in rows if r["stratum"] == s]) for s in strata},
            "not_evaluated": [r for r in rows if not r["evaluated"]], "schools": [r for r in rows if r["evaluated"]]}
