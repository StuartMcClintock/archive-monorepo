"""Import releases into the registry. Each release is added once, in one transaction, and never overwritten."""
import csv
import json
import os
import re
import sqlite3
import collections

from . import adapters, fetch, readers

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RAW = os.path.join(ROOT, "data", "raw")
DATABASE = os.path.join(ROOT, "data", "registry.sqlite")
MANIFEST = os.path.join(HERE, "sources.json")
CURATED = os.path.join(ROOT, "data", "curated", "institution_links.csv")
PREFIX = {"public_school": "nces:sch:", "private_school": "nces:pss:", "local_agency": "nces:lea:",
          "state_agency": "nces:sea:"}
SCHEMA_VERSION = "1"


def manifest(path=MANIFEST):
    with open(path) as stream:
        return json.load(stream)


def connect(path):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA foreign_keys = ON")
    if new:
        with open(os.path.join(HERE, "schema.sql")) as stream:
            db.executescript(stream.read())
        db.execute("INSERT INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    found = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    if found != SCHEMA_VERSION:
        raise RuntimeError(f"{path} uses schema {found}; this code expects {SCHEMA_VERSION}. Run: python3 -m registry rebuild")
    return db


class Loader:
    """What adapters use to write to the unified tables."""

    def __init__(self, db, release_id, school_year):
        self.db, self.release_id, self.year = db, release_id, school_year
        self.unions, self.authorizers, self.pending = {}, [], {}
        self.waiting = []  # rows that refer to a source record, written just after it
        self.known = {row[0] for row in db.execute("SELECT institution_id FROM institution")}
        self.identifiers = {}
        self.optional = [c[1] for c in db.execute("PRAGMA table_info(snapshot)") if not c[3] and not c[5]]

    def institution(self, kind, number, identifiers):
        institution_id = PREFIX[kind] + number
        if institution_id not in self.known:
            self.db.execute("INSERT INTO institution (institution_id, kind) VALUES (?, ?)", (institution_id, kind))
            self.known.add(institution_id)
        for scheme, value in identifiers.items():
            self.identify(institution_id, scheme, value)
        return institution_id

    def identify(self, institution_id, scheme, value):
        if value:
            self.identifiers[(institution_id, scheme, value)] = None

    def snapshot(self, institution_id, record_id, fields):
        values = {k: v for k, v in fields.values.items() if v is not None}
        reasons = {column: fields.reasons.get(column) or
                   ("unrecognized_code" if column in fields.values else "not_in_dataset")
                   for column in self.optional if column not in values}
        values["null_reasons"] = json.dumps(reasons, sort_keys=True, separators=(",", ":"))
        self.add("snapshot", institution_id, record_id, values)

    def add(self, table, institution_id, record_id, values):
        values = dict(values, institution_id=institution_id, record_id=record_id,
                      release_id=self.release_id, school_year=self.year)
        self.waiting.append((f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                             list(values.values())))

    def flush(self):
        for statement, values in self.waiting:
            self.db.execute(statement, values)
        self.waiting.clear()

    def relate(self, subject, kind, obj, basis, evidence):
        self.db.execute("INSERT INTO relationship VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (subject, kind, obj, self.release_id, self.year, basis, evidence))

    def problem(self, code, institution_id, detail):
        self.db.execute("INSERT INTO discrepancy VALUES (?, ?, ?, ?)", (self.release_id, code, institution_id, detail))

    def finish(self):
        self.db.executemany(
            "INSERT INTO institution_identifier VALUES (?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET "
            "first_year = min(first_year, excluded.first_year), last_year = max(last_year, excluded.last_year)",
            [key + (self.year, self.year) for key in self.identifiers])
        for (state, code), members in self.unions.items():
            heads = [lea for lea, kind in members if kind == "3"]
            for lea, kind in members:
                if kind == "3":
                    continue
                if not heads:
                    self.problem("supervisory_union_not_found", lea, f"UNION={state} {code}")
                for head in heads:
                    self.relate(lea, "component_of", head, "derived", f"shared UNION code {state} {code}")
        for school, position, state, number, name in self.authorizers:
            match = self.match_authorizer(state, number, name)
            self.db.execute("INSERT INTO charter_authorizer VALUES (?, ?, ?, ?, ?, ?)",
                            (school, self.release_id, position, number, name, match))
            if match:
                self.db.execute("INSERT OR IGNORE INTO relationship VALUES (?, 'authorized_by', ?, ?, ?, 'derived', ?)",
                                (school, match, self.release_id, self.year, "authorizer ID and name both match"))
        for school, entry in self.pending.items():
            record = entry.pop("record_id")
            self.add("enrollment", school, record, entry)
        self.flush()

    def match_authorizer(self, state, number, name):
        """Link an authorizer to an agency only if its ID and its name both agree; IDs alone mislead."""
        if not number or not name:
            return None
        if not hasattr(self, "agencies"):
            self.agencies = collections.defaultdict(set)
            for lea, value, title in self.db.execute(
                    "SELECT x.institution_id, x.value, s.name FROM institution_identifier x JOIN snapshot s USING (institution_id) "
                    "WHERE x.scheme IN ('LEAID', 'ST_LEAID') AND s.school_year = ?", (self.year,)):
                self.agencies[(value, _plain(title))].add(lea)
        found = self.agencies.get((number, _plain(name)), set()) | self.agencies.get((f"{state}-{number}", _plain(name)), set())
        return found.pop() if len(found) == 1 else None


def _plain(name):
    return re.sub(r"[^A-Z0-9]", "", name.upper())


def import_release(db, source, publisher, raw=RAW, log=print):
    """Add one release. Returns its id, or None if this exact file is already imported."""
    dataset = source["dataset"]
    adapter, required, selected, _, rank = adapters.DATASETS[dataset]
    path = os.path.join(raw, source["folder"], source["url"].rsplit("/", 1)[1])
    with open(path + ".source.json") as stream:
        note = json.load(stream)
    digest = fetch.sha256(path)
    if digest != note["sha256"]:
        raise RuntimeError(f"{path} has changed since it was downloaded; delete it and its .source.json to fetch it again")
    label = "/".join(filter(None, [dataset, source["school_year"], source["version"]]))
    release_id = f"{label}/{digest[:8]}"
    if db.execute("SELECT 1 FROM release WHERE release_id = ?", (release_id,)).fetchone():
        return None
    member, fields, rows = readers.open_table(path, dataset)
    missing = [name for name in required if name not in fields]
    if missing:
        raise readers.SourceFormatError(f"{member} has no {', '.join(missing)} column; its layout may have changed")
    log(f"importing {release_id}")
    db.execute("BEGIN")
    try:
        final = source["release_status"] == "final"
        sort_key = f"{source['school_year']}|{rank}|{int(final)}|{source['version'] or ''}|{note['retrieved_at']}"
        db.execute("INSERT INTO release VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,?,?)", (
            release_id, dataset, source["title"], publisher, source["school_year"], source["version"],
            source["release_status"], source["as_of_date"], source["publication"], source["url"], source["landing_page"],
            source["terms"], os.path.relpath(path, raw), member, digest, note["bytes"], note["retrieved_at"],
            note["remote_modified"], "Only the two school-total rows per school are stored; the full file is kept in data/raw."
            if selected else None, sort_key, fetch.now()))
        _documentation(db, release_id, source, fields, raw)
        load = Loader(db, release_id, source["school_year"])
        total = kept = 0
        base = db.execute("SELECT coalesce(max(record_id), 0) FROM source_record").fetchone()[0]
        for total, values in enumerate(rows, 1):
            row = dict(zip(fields, values))
            if selected and not selected(row):
                continue
            kept += 1
            try:
                institution_id = adapter(load, row, base + kept)
            except Exception as error:
                raise type(error)(f"{member}, data row {total}: {error}") from error
            db.execute("INSERT INTO source_record VALUES (?, ?, ?, ?, ?)", (
                base + kept, release_id, total, institution_id, json.dumps(values, ensure_ascii=False, separators=(",", ":"))))
            load.flush()
        load.finish()
        db.execute("UPDATE release SET source_rows = ?, kept_rows = ? WHERE release_id = ?", (total, kept, release_id))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return release_id


def _documentation(db, release_id, source, fields, raw):
    layout = {}
    documents = list(source["documents"])
    if source.get("companion"):
        documents.append(["File layout and published statistics", source["companion"]])
        layout = readers.companion_layout(os.path.join(raw, source["folder"], source["companion"].rsplit("/", 1)[1]))
    for position, name in enumerate(fields):
        description, allowed = layout.get(name, (None, None))
        db.execute("INSERT INTO source_field VALUES (?, ?, ?, ?, ?)", (release_id, position, name, description, allowed))
    for title, url in documents:
        path = os.path.join(raw, source["folder"], url.rsplit("/", 1)[1])
        with open(path + ".source.json") as stream:
            note = json.load(stream)
        db.execute("INSERT INTO release_document VALUES (?, ?, ?, ?, ?, ?)",
                   (release_id, title, url, os.path.relpath(path, raw), note["sha256"], note["retrieved_at"]))


def refresh(db, curated=CURATED):
    """Recompute everything that depends on which record is newest."""
    db.execute("BEGIN")
    try:
        for table in ("current_record", "institution_search", "curated_link"):
            db.execute(f"DELETE FROM {table}")
        db.execute("""UPDATE institution SET
            first_year = (SELECT min(school_year) FROM snapshot s WHERE s.institution_id = institution.institution_id),
            last_year = (SELECT max(school_year) FROM snapshot s WHERE s.institution_id = institution.institution_id)""")
        for kind, year in db.execute("SELECT kind, max(last_year) FROM institution GROUP BY kind").fetchall():
            db.execute("UPDATE institution SET in_latest_release = (last_year IS ?) WHERE kind = ?", (year, kind))

        def newest(table, key):
            return (f"SELECT institution_id, {key} FROM (SELECT t.institution_id, t.{key}, ROW_NUMBER() OVER "
                    f"(PARTITION BY t.institution_id ORDER BY r.sort_key DESC) AS pick FROM {table} t JOIN release r "
                    f"USING (release_id)) WHERE pick = 1")
        db.execute(f"INSERT INTO current_record (institution_id, snapshot_id) {newest('snapshot', 'snapshot_id')}")
        for table, key in (("geography", "geography_id"), ("school_characteristics", "characteristics_id"),
                           ("enrollment", "enrollment_id")):
            pairs = db.execute(newest(table, key)).fetchall()
            db.executemany(f"UPDATE current_record SET {key} = ? WHERE institution_id = ?", [(b, a) for a, b in pairs])
        db.execute("""UPDATE current_record SET agency_id = (
            SELECT r.object_id FROM relationship r JOIN snapshot s ON s.release_id = r.release_id
            WHERE s.snapshot_id = current_record.snapshot_id AND r.subject_id = current_record.institution_id
              AND r.type = 'administered_by')""")
        db.execute("""INSERT INTO institution_search (name, city, institution_id)
            SELECT s.name, s.city, c.institution_id FROM current_record c JOIN snapshot s USING (snapshot_id)""")
        if os.path.exists(curated):
            with open(curated, newline="") as stream:
                for line in csv.DictReader(stream):
                    db.execute("INSERT INTO curated_link VALUES (:from_id, :link_type, :to_id, :effective_date, :evidence_url, :note)", line)
        db.execute("INSERT OR REPLACE INTO meta VALUES ('updated_at', ?)", (fetch.now(),))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("ANALYZE")


def download(sources, raw=RAW, log=print):
    """Fetch every file in the manifest that is not already on disk. Returns the releases ready to import."""
    ready = []
    for source in sources:
        folder = os.path.join(raw, source["folder"])
        path = os.path.join(folder, source["url"].rsplit("/", 1)[1])
        if source.get("manual"):
            if not os.path.exists(path):
                log(f"skipping {source['title']}: it requires accepting terms yourself. See 'Private school survey data' in registry/README.md")
                continue
            if not os.path.exists(path + ".source.json"):
                fetch.describe(path, source["url"])
        else:
            fetch.fetch(source["url"], folder, log)
        for url in [d[1] for d in source["documents"]] + ([source["companion"]] if source.get("companion") else []):
            fetch.fetch(url, folder, log)
        ready.append(source)
    return ready


def update(database=DATABASE, raw=RAW, sources=None, curated=CURATED, log=print):
    """Import whatever the manifest lists that the database does not have yet."""
    content = sources or manifest()
    ready = download(content["releases"], raw, log)
    order = list(adapters.DATASETS)
    ready.sort(key=lambda s: (s["school_year"], order.index(s["dataset"])))
    db = connect(database)
    try:
        added = [r for r in (import_release(db, s, content["publisher"], raw, log) for s in ready) if r]
        refresh(db, curated)
    finally:
        db.close()
    return added


def rebuild(database=DATABASE, **options):
    """Build from scratch beside the existing database, then swap it in only if every import succeeded."""
    fresh = database + ".new"
    if os.path.exists(fresh):
        os.remove(fresh)
    added = update(fresh, **options)
    os.replace(fresh, database)
    return added
