"""Read NCES source files (zipped CSV, pipe-delimited text, XLSX) with the standard library only."""
import csv
import io
import re
import zipfile
import xml.etree.ElementTree as ET

EDGE_COMMON = ["CBSA", "NMCBSA", "CBSATYPE", "CSA", "NMCSA", "CD", "SLDL", "SLDU", "SCHOOLYEAR"]
EDGE_PLACE = ["NAME", "OPSTFIPS", "STREET", "CITY", "STATE", "ZIP", "STFIP", "CNTY", "NMCNTY"]
# The EDGE text files have no header row; these layouts are from the NCES technical documentation.
HEADERLESS = {
    "edge_public_school": ["NCESSCH", "LEAID"] + EDGE_PLACE + ["LOCALE", "LAT", "LON"] + EDGE_COMMON,
    "edge_public_agency": ["LEAID"] + EDGE_PLACE + ["LAT", "LON"] + EDGE_COMMON + ["LOCALE"] + [
        "PCT_CITY11", "PCT_CITY12", "PCT_CITY13", "PCT_SUB21", "PCT_SUB22", "PCT_SUB23",
        "PCT_TOWN31", "PCT_TOWN32", "PCT_TOWN33", "PCT_RURAL41", "PCT_RURAL42", "PCT_RURAL43"],
}


class SourceFormatError(Exception):
    """The file does not look the way its documentation says it should."""


def open_table(path, dataset):
    """Return (member name, field names, iterator of value lists) for a source file."""
    archive = zipfile.ZipFile(path)
    names = [n for n in archive.namelist() if not n.endswith("/")]
    for suffix in (".csv", ".txt", ".xlsx"):
        members = [n for n in names if n.lower().endswith(suffix)]
        if members:
            break
    if len(members) != 1:
        raise SourceFormatError(f"{path}: expected one data file, found {members or names}")
    member = members[0]
    if suffix == ".xlsx":
        rows = read_xlsx(io.BytesIO(archive.read(member)))
        fields = [f or "" for f in next(rows)]
        return member, fields, _checked(rows, fields, member, pad=True)
    text = io.TextIOWrapper(archive.open(member), encoding="utf-8-sig", newline="")
    if suffix == ".txt":
        rows = csv.reader(text, delimiter="|")
    else:
        rows = csv.reader(text)
    first = next(rows)
    layout = HEADERLESS.get(dataset)
    if layout and first[0] != layout[0]:
        if len(first) != len(layout):
            raise SourceFormatError(f"{member}: {len(first)} columns, documentation lists {len(layout)}")
        return member, layout, _checked(_chain(first, rows), layout, member)
    return member, first, _checked(rows, first, member)


def _chain(first, rest):
    yield first
    yield from rest


def _checked(rows, fields, member, pad=False):
    for number, row in enumerate(rows, 1):
        if pad:
            row = row + [None] * (len(fields) - len(row))
        if len(row) != len(fields):
            raise SourceFormatError(f"{member}: data row {number} has {len(row)} values, expected {len(fields)}")
        yield row


_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def read_xlsx(source, sheet=None):
    """Yield rows of a worksheet (the first, or by name) as lists of text; empty cells are None."""
    book = zipfile.ZipFile(source)
    strings = []
    if "xl/sharedStrings.xml" in book.namelist():
        for item in ET.fromstring(book.read("xl/sharedStrings.xml")).iter(_NS + "si"):
            strings.append("".join(t.text or "" for t in item.iter(_NS + "t")))
    targets = {r.get("Id"): r.get("Target") for r in ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))}
    for entry in ET.fromstring(book.read("xl/workbook.xml")).iter(_NS + "sheet"):
        if sheet is None or entry.get("name") == sheet:
            target = targets[entry.get(_REL)].lstrip("/")
            break
    else:
        raise SourceFormatError(f"worksheet {sheet!r} not found")
    with book.open(target if target.startswith("xl/") else "xl/" + target) as stream:
        for _, node in ET.iterparse(stream):
            if node.tag != _NS + "row":
                continue
            row = []
            for cell in node.iter(_NS + "c"):
                ref = cell.get("r")
                column = len(row)
                if ref:
                    column = 0
                    for letter in re.match(r"[A-Z]+", ref).group():
                        column = column * 26 + ord(letter) - 64
                    column -= 1
                value = cell.find(_NS + "v")
                if cell.get("t") == "inlineStr":
                    text = "".join(t.text or "" for t in cell.iter(_NS + "t"))
                elif value is None:
                    text = None
                elif cell.get("t") == "s":
                    text = strings[int(value.text)]
                else:
                    text = value.text
                row.extend([None] * (column + 1 - len(row)))
                row[column] = text
            node.clear()
            yield row


def companion_layout(path):
    """Field definitions from an NCES companion workbook: {name: (description, allowed values)}."""
    rows = read_xlsx(path, "File Layout")
    header = [(c or "").strip() for c in next(rows)]
    name = header.index("Variable Name")
    description = header.index("Description")
    allowed = next((i for i, c in enumerate(header) if c.startswith("Categorical")), None)
    layout = {}
    for row in rows:
        row = row + [None] * (len(header) - len(row))
        if row[name]:
            values = row[allowed] if allowed is not None else None
            layout[row[name].strip()] = (row[description], values)
    return layout


def companion_frequencies(path):
    """Published value counts from an NCES companion workbook: {field: {value label: count}}."""
    tables, field = {}, None
    for row in read_xlsx(path, "Stats-Cat"):
        cells = [c for c in row if c not in (None, "")]
        if len(cells) == 1 and re.fullmatch(r"[A-Z][A-Z0-9_]*", cells[0].strip()):
            field = cells[0].strip()
            tables[field] = {}
        elif field and len(row) > 1 and row[0] and row[1] and re.fullmatch(r"[\d.]+", row[1]):
            tables[field][row[0].strip()] = int(float(row[1]))
    return tables
