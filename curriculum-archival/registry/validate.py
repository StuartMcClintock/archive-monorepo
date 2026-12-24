"""Check the registry against its source files and NCES's published figures, and describe its gaps."""
import collections
import json
import os
import re

from . import adapters, build, fetch, readers

FAIL, WARN, PASS, INFO = "FAIL", "WARN", "PASS", "INFO"
CORE = {  # unified column: source field, for direct comparison with the raw row
    "ccd_state_directory": {"name": "SEA_NAME", "state": "ST", "city": "LCITY", "zip": "LZIP", "website": "WEBSITE", "phone": "PHONE"},
    "ccd_agency_directory": {"name": "LEA_NAME", "state": "ST", "city": "LCITY", "zip": "LZIP", "website": "WEBSITE",
                             "phone": "PHONE", "status": "SY_STATUS_TEXT", "type": "LEA_TYPE_TEXT"},
    "ccd_school_directory": {"name": "SCH_NAME", "state": "ST", "city": "LCITY", "zip": "LZIP", "website": "WEBSITE",
                             "phone": "PHONE", "status": "SY_STATUS_TEXT", "type": "SCH_TYPE_TEXT"},
    "edge_private_school": {"name": "NAME", "state": "STATE", "street": "STREET", "city": "CITY", "zip": "ZIP"},
}


class Report:
    def __init__(self):
        self.checks = []

    def add(self, level, title, detail):
        self.checks.append({"result": level, "check": title, "detail": detail})

    def test(self, ok, title, detail, otherwise=FAIL):
        self.add(PASS if ok else otherwise, title, detail)

    @property
    def failed(self):
        return any(c["result"] == FAIL for c in self.checks)


def validate(db, raw=build.RAW, sources=None):
    report = Report()
    one = lambda q, *p: db.execute(q, p).fetchone()[0]
    entries = {s["url"]: s for s in (sources or build.manifest())["releases"]}

    report.test(one("PRAGMA integrity_check") == "ok", "Database file integrity", "SQLite integrity check")
    broken = db.execute("PRAGMA foreign_key_check").fetchall()
    report.test(not broken, "References between tables", f"{len(broken)} broken references")

    releases = db.execute("SELECT release_id, dataset, source_url, file_path, file_sha256, kept_rows, source_rows FROM release ORDER BY release_id").fetchall()
    for release_id, dataset, url, file_path, digest, kept, total in releases:
        _against_file(db, report, raw, release_id, dataset, file_path, digest, kept, total)
        entry = entries.get(url, {})
        if entry.get("companion"):
            _against_companion(db, report, raw, entry, release_id, dataset)
        _against_totals(db, report, entry, release_id, dataset)
    _structure(db, report, one)
    return report


def _against_file(db, report, raw, release_id, dataset, file_path, digest, kept, total):
    """Compare every stored value with a fresh read of the source file."""
    path = os.path.join(raw, file_path)
    if not os.path.exists(path):
        report.add(WARN, f"{release_id}: source file", f"{file_path} is not on disk, so stored rows were not rechecked")
        return
    report.test(fetch.sha256(path) == digest, f"{release_id}: source file unchanged", "SHA-256 matches the recorded value")
    _, fields, rows = readers.open_table(path, dataset)
    selected = adapters.DATASETS[dataset][2]
    stored = db.execute("SELECT row_number, field_values FROM source_record WHERE release_id = ? ORDER BY row_number", (release_id,))
    different = compared = count = 0
    for count, values in enumerate(rows, 1):
        if selected and not selected(dict(zip(fields, values))):
            continue
        compared += 1
        saved = stored.fetchone()
        different += saved is None or saved[0] != count or json.loads(saved[1]) != values
    extra = len(stored.fetchall())
    report.test(not different and not extra and compared == kept and count == total, f"{release_id}: rows match source",
                f"{compared:,} stored rows compared field by field with the file ({count:,} rows); {different + extra} differ")
    core = CORE.get(dataset)
    if core:
        position = {name: i for i, name in enumerate(fields)}
        wrong = collections.Counter()
        for row in db.execute(f"SELECT r.field_values, {', '.join('s.' + c for c in core)}, s.null_reasons FROM snapshot s "
                              "JOIN source_record r USING (record_id) WHERE s.release_id = ?", (release_id,)):
            values, reasons = json.loads(row[0]), json.loads(row[-1])
            for (column, source), value in zip(core.items(), row[1:-1]):
                original = (values[position[source]] or "").strip()
                if value != original and not (value is None and (original == "" or reasons.get(column, "").startswith(("placeholder", "not_a_web_address")))):
                    wrong[column] += 1
        report.test(not wrong, f"{release_id}: unified values match source", f"{', '.join(core)}: {sum(wrong.values())} differences {dict(wrong) or ''}".strip())


def _against_companion(db, report, raw, entry, release_id, dataset):
    """Compare value counts with the frequency tables NCES publishes beside each file."""
    if dataset == "ccd_school_membership":
        return  # only the school totals are stored, so NCES's row counts do not apply
    path = os.path.join(raw, entry["folder"], entry["companion"].rsplit("/", 1)[1])
    fields = {name: i for i, name in db.execute("SELECT position, name FROM source_field WHERE release_id = ?", (release_id,))}
    published = {f: t for f, t in readers.companion_frequencies(path).items() if f in fields and t}
    counts = {f: collections.Counter() for f in published}
    for (values,) in db.execute("SELECT field_values FROM source_record WHERE release_id = ?", (release_id,)):
        values = json.loads(values)
        for field in published:
            counts[field][values[fields[field]] or ""] += 1
    compared, wrong = 0, []
    for field, table in published.items():
        for label, expected in table.items():
            candidates = [label, re.split(r"\s*-\s*", label, maxsplit=1)[0]]
            lowered = {k.lower(): n for k, n in counts[field].items()}
            actual = next((lowered[c.lower()] for c in candidates if c.lower() in lowered), 0)
            compared += 1
            if actual != expected:
                wrong.append(f"{field} {label!r}: published {expected:,}, found {actual:,}")
    report.test(compared and not wrong, f"{release_id}: published frequencies",
                f"{compared} counts across {len(published)} fields compared with the NCES companion file; {len(wrong)} differ"
                + (": " + "; ".join(wrong[:8]) if wrong else ""), WARN)


def _against_totals(db, report, entry, release_id, dataset):
    published = entry.get("published")
    if not published:
        return
    states = ("SELECT count(*) FROM snapshot s JOIN source_record r USING (record_id) JOIN source_field f ON f.release_id = r.release_id "
              "AND f.name = 'FIPST' WHERE s.release_id = ? AND s.is_operating = 1 AND "
              "CAST(json_extract(r.field_values, '$[' || f.position || ']') AS INTEGER) <= 56")
    results = []
    for label, expected in published.items():
        if label == "source":
            continue
        if label == "rows":
            actual = db.execute("SELECT kept_rows FROM release WHERE release_id = ?", (release_id,)).fetchone()[0]
        elif label == "operating_50_states_dc":
            actual = db.execute(states, (release_id,)).fetchone()[0]
            if dataset == "ccd_agency_directory":  # NCES counts New York City's component districts as one agency
                actual -= db.execute("SELECT count(*) FROM relationship r JOIN snapshot s ON s.institution_id = r.subject_id AND "
                                     "s.release_id = r.release_id WHERE r.release_id = ? AND r.type = 'component_of' AND s.state = 'NY' "
                                     "AND s.is_operating = 1", (release_id,)).fetchone()[0]
        elif label == "charter":
            actual = db.execute(states + " AND s.is_charter = 1", (release_id,)).fetchone()[0]
        else:
            actual = db.execute(states + " AND s.type = ?", (release_id, label)).fetchone()[0]
        results.append((label.replace("_", " "), expected, actual))
    report.test(all(e == a for _, e, a in results), f"{release_id}: published totals",
                "; ".join(f"{n} {a:,}" + ("" if e == a else f" (published {e:,})") for n, e, a in results) + f". Source: {published['source']}")


def _structure(db, report, one):
    rows = one("SELECT count(*) FROM (SELECT s.institution_id, s.release_id FROM snapshot s JOIN institution i USING (institution_id) "
               "LEFT JOIN relationship r ON r.subject_id = s.institution_id AND r.release_id = s.release_id AND r.type = 'administered_by' "
               "WHERE i.kind = 'public_school' GROUP BY 1, 2 HAVING count(r.object_id) != 1)")
    report.test(rows == 0, "Every public school has exactly one reporting agency per release", f"{rows} exceptions")
    rows = one("SELECT count(*) FROM relationship r JOIN institution i ON i.institution_id = r.subject_id WHERE i.kind = 'private_school'")
    report.test(rows == 0, "No private school is attached to a public agency", f"{rows} exceptions")
    rows = one("SELECT count(*) FROM institution i LEFT JOIN current_record c USING (institution_id) WHERE c.institution_id IS NULL")
    report.test(rows == 0, "Every institution has a directory record", f"{rows} appear only in supplementary files or as an agency reference", WARN)
    rows = one("""SELECT count(*) FROM institutions a WHERE a.kind = 'local_agency' AND a.operating_schools IS NOT
                  (SELECT count(*) FROM institutions s WHERE s.agency_id = a.institution_id AND s.is_operating = 1 AND s.school_year = a.school_year)
                  AND a.in_latest_release = 1""")
    report.test(rows == 0, "Operating schools per agency", f"{rows} agencies differ from the count NCES publishes in OPERATIONAL_SCHOOLS", WARN)
    differ = one("""SELECT count(*) FROM geography g JOIN release gr ON gr.release_id = g.release_id
        JOIN source_record r ON r.record_id = g.record_id JOIN source_field f ON f.release_id = r.release_id AND f.name = 'NAME'
        JOIN yearly_snapshot s ON s.institution_id = g.institution_id AND s.school_year = g.school_year
        WHERE json_extract(r.field_values, '$[' || f.position || ']') != s.name""")
    report.test(differ == 0, "Location files agree with directories on names", f"{differ} differ", WARN)
    for code, count in db.execute("SELECT code, count(*) FROM discrepancy GROUP BY code"):
        report.add(WARN, f"Import discrepancy: {code}", f"{count:,} recorded in the discrepancy table")

    reported, matched = db.execute("SELECT count(*), count(matched_institution_id) FROM charter_authorizer").fetchone()
    report.add(INFO, "Charter authorizers", f"{matched:,} of {reported:,} reported authorizers matched an agency on both ID and name; "
               "the rest are kept as reported and not linked")
    rows = one("SELECT count(*) FROM institutions WHERE null_reasons LIKE '%not_a_web_address%'")
    report.add(INFO, "Unusable websites", f"{rows} current records report something other than a web address, such as a street address; "
               "website is NULL and the original text is in null_reasons")
    groups = db.execute("""SELECT count(*), sum(n) FROM (SELECT count(*) n FROM institutions WHERE is_operating = 1 AND kind LIKE '%school'
        AND street IS NOT NULL GROUP BY upper(name), upper(street), zip HAVING count(*) > 1)""").fetchone()
    report.add(INFO, "Possible duplicates", f"{groups[0]} groups ({groups[1] or 0} schools) share a name, street and ZIP code under different NCES IDs; "
               "they are kept separate")


def coverage(db):
    """Counts and fill rates for operating institutions, by kind."""
    columns = ["website", "phone", "street", "level", "lowest_grade", "students", "latitude", "virtual_status"]
    return [dict(zip(["kind", "all_records", "operating"] + columns, row)) for row in db.execute(
        f"SELECT kind, count(*), sum(is_operating), {', '.join(f'count({c}) FILTER (WHERE is_operating = 1)' for c in columns)} "
        "FROM institutions GROUP BY kind ORDER BY 2 DESC")]


LIMITS = """- **Private schools are incomplete.** The file holds the {private:,} schools that completed the 2023-24 survey. NCES lists 6,809 more eligible schools that did not respond, and its weighted estimate is 30,553 private schools in total. A private school missing here may still exist.
- **Private school attributes are thin.** The public-domain location file gives name, address and location only. Grades, religious orientation, type, phone and enrollment are in the PSS survey file, which has separate terms (see registry/README.md). NCES does not publish private school websites in either file.
- **Years differ.** Public data describes 2025-26; private data describes 2023-24. The next private survey is expected in spring 2027.
- **A blank website is unknown, not absent.** Many schools also list their district's website as their own.
- **Grades can be unreported.** When `grades_status` is `not_reported`, every `offers_*` column is NULL rather than 0.
- **Relationships are as reported.** Each public school has one reporting agency. Charter networks, management companies and informal partnerships are not in these files.
- **Closures and renames** appear as they are reported each year. NCES does not publish a list of mergers or successor schools, so those links must be curated."""


def write(report, db, folder):
    os.makedirs(folder, exist_ok=True)
    cover = coverage(db)
    releases = db.execute("SELECT title, school_year, coalesce(version, ''), kept_rows, retrieved_at, release_id FROM release ORDER BY dataset, school_year").fetchall()
    tally = collections.Counter(c["result"] for c in report.checks)
    states = db.execute("SELECT state, sum(kind = 'public_school'), sum(kind = 'private_school'), sum(kind = 'local_agency') FROM institutions "
                        "WHERE is_operating = 1 GROUP BY state ORDER BY state").fetchall()
    with open(os.path.join(folder, "validation.json"), "w") as out:
        json.dump({"generated_at": fetch.now(), "checks": report.checks, "coverage": cover}, out, indent=2)
    lines = ["# Registry validation report", "", f"Generated {fetch.now()}. {tally[PASS]} passed, {tally[FAIL]} failed, {tally[WARN]} warnings.", "",
             "## Checks", "", "| Result | Check | Detail |", "|---|---|---|"]
    clean = lambda text: str(text).replace("|", "\\|").replace("\n", " ")
    lines += [f"| {c['result']} | {clean(c['check'])} | {clean(c['detail'])} |" for c in report.checks]
    lines += ["", "## Coverage", "", "Percentages are of operating institutions that have a value.", "",
              "| Kind | All records | Operating | " + " | ".join(k.replace("_", " ") for k in list(cover[0])[3:]) + " |", "|---|" + "---:|" * (len(cover[0]) - 1)]
    for row in cover:
        cells = [f"{100 * row[k] / row['operating']:.1f}%" if row["operating"] else "" for k in list(row)[3:]]
        lines.append(f"| {row['kind']} | {row['all_records']:,} | {row['operating']:,} | " + " | ".join(cells) + " |")
    lines += ["", "## Limitations", "", LIMITS.format(private=next((r["all_records"] for r in cover if r["kind"] == "private_school"), 0)),
              "", "## Releases", "", "| Dataset | School year | Version | Rows stored | Retrieved | Release ID |", "|---|---|---|---:|---|---|"]
    lines += [f"| {t} | {y} | {v} | {n:,} | {r} | `{i}` |" for t, y, v, n, r, i in releases]
    lines += ["", "## Operating institutions by state or jurisdiction", "", "BI is the Bureau of Indian Education and DD the Department of Defense.", "",
              "| State | Public schools | Private schools | Local agencies |", "|---|---:|---:|---:|"]
    lines += [f"| {s} | {a:,} | {b:,} | {c:,} |" for s, a, b, c in states]
    path = os.path.join(folder, "validation.md")
    with open(path, "w") as out:
        out.write("\n".join(lines) + "\n")
    return path
