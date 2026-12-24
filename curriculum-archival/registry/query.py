"""Read-only access to the registry.

    from registry import Registry
    with Registry() as r:
        for school in r.search("lincoln high", state="NE"):
            print(school["institution_id"], school["name"], school["website"])
"""
import json
import os
import re
import sqlite3

DATABASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "registry.sqlite")
KINDS = ("public_school", "private_school", "local_agency", "state_agency")


class Registry:
    def __init__(self, path=DATABASE):
        if not os.path.exists(path):
            raise FileNotFoundError(f"{path} does not exist. Build it with: python3 -m registry update")
        self.db = sqlite3.connect("file:" + path.replace("?", "%3f").replace("#", "%23") + "?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def sql(self, query, parameters=()):
        """Run any read-only query and return a list of dicts."""
        return [dict(row) for row in self.db.execute(query, parameters)]

    def resolve(self, identifier):
        """Accept a registry id, or any NCES or state identifier that belongs to exactly one institution."""
        if self.db.execute("SELECT 1 FROM institution WHERE institution_id = ?", (identifier,)).fetchone():
            return identifier
        found = [r[0] for r in self.db.execute(
            "SELECT DISTINCT institution_id FROM institution_identifier WHERE value = ? AND scheme != 'SCHID'", (identifier,))]
        if len(found) > 1:
            raise LookupError(f"{identifier} matches several institutions: {', '.join(found)}")
        if not found:
            raise LookupError(f"no institution has the identifier {identifier}")
        return found[0]

    def get(self, identifier):
        """The newest description of one institution."""
        row = self.sql("SELECT * FROM institutions WHERE institution_id = ?", (self.resolve(identifier),))
        if not row:
            raise LookupError(f"{identifier} is referred to by a source file but has no directory record")
        return _decode(row[0])

    def search(self, text=None, state=None, kind=None, operating=True, offers=None, limit=50):
        """Find institutions. `state` is where it is located or administered; `offers` is a grade such as '09' or 'KG'."""
        where, values = [], []
        if text:
            words = re.findall(r"\w+", text)
            if not words:
                return []
            where.append("institution_id IN (SELECT institution_id FROM institution_search WHERE institution_search MATCH ?)")
            values.append(" ".join(f'"{w}"*' for w in words))
        if state:
            where.append("(state = ? OR location_state = ?)")
            values += [state.upper()] * 2
        if kind:
            if kind not in KINDS:
                raise ValueError(f"kind must be one of {', '.join(KINDS)}")
            where.append("kind = ?")
            values.append(kind)
        if operating is not None:
            where.append("is_operating = ?")
            values.append(int(operating))
        if offers:
            grade = offers.lower().zfill(2)
            if not re.fullmatch(r"pk|kg|0[1-9]|1[0-3]", grade):
                raise ValueError("offers must be PK, KG or a grade from 1 to 13")
            where.append(f"offers_{grade} = 1")
        query = "SELECT * FROM institutions" + (" WHERE " + " AND ".join(where) if where else "")
        return [_decode(r) for r in self.sql(query + " ORDER BY name, institution_id LIMIT ?", values + [limit])]

    def schools_of(self, agency, operating=True):
        """Schools administered by an agency, including those of its component agencies."""
        agency = self.resolve(agency)
        return [_decode(r) for r in self.sql("""
            SELECT * FROM institutions WHERE kind = 'public_school' AND (:op IS NULL OR is_operating = :op) AND agency_id IN (
              SELECT :id UNION SELECT subject_id FROM relationship r JOIN institutions a ON a.institution_id = r.subject_id
              WHERE r.object_id = :id AND r.type = 'component_of' AND r.release_id = a.release_id) ORDER BY name""",
            {"id": agency, "op": None if operating is None else int(operating)})]

    def relationships(self, identifier):
        """Every reported or derived relationship, in either direction, for all years."""
        institution_id = self.resolve(identifier)
        return self.sql("SELECT * FROM relationship WHERE subject_id = ? OR object_id = ? ORDER BY school_year DESC, type",
                        (institution_id, institution_id))

    def history(self, identifier):
        """One description per release, newest first."""
        return [_decode(r) for r in self.sql(
            "SELECT s.* FROM snapshot s JOIN release r USING (release_id) WHERE institution_id = ? ORDER BY r.sort_key DESC",
            (self.resolve(identifier),))]

    def source(self, identifier):
        """Original values from every source file: {release_id: [{field: value}, …]}."""
        records = {}
        for row in self.sql("SELECT * FROM source_values WHERE institution_id = ? ORDER BY record_id", (self.resolve(identifier),)):
            records.setdefault(row["release_id"], {}).setdefault(row["record_id"], {})[row["field"]] = row["value"]
        return {release: list(rows.values()) for release, rows in records.items()}


def _decode(row):
    row["null_reasons"] = json.loads(row["null_reasons"])
    return row
