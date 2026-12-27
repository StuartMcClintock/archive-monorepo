"""Download the federal source files once, and read them with the standard library only."""

import csv
import datetime
import hashlib
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin",
    "WY": "Wyoming",
}

# The agency list behind the FBI's public Crime Data Explorer. The documented API serves the same
# data, but needs a key.
FBI = "https://cde.ucr.cjis.gov/LATEST/agency/byStateAbbr/{state}"
# A new listing appears about once a year: https://www.census.gov/programs-surveys/gus.html
CENSUS = "https://www2.census.gov/programs-surveys/gus/datasets/2025/gov_units_2025.zip"
DOTGOV = "https://raw.githubusercontent.com/cisagov/dotgov-data/main/current-full.csv"

AGENT = {"User-Agent": "Mozilla/5.0 (compatible; dataset-fetcher)"}


class SourceError(Exception):
    """A source could not be downloaded, or does not look as expected."""


def files():
    """Every source file as (file name, URL)."""
    listed = [("census_governments.zip", CENSUS), ("dotgov_domains.csv", DOTGOV)]
    return listed + [(f"fbi_{state}.json", FBI.format(state=state)) for state in STATES]


def download(folder, refresh=False, log=print, *, offline=False):
    """Fetch missing files, or all of them. Return one provenance record per file."""
    folder.mkdir(parents=True, exist_ok=True)

    def one(item):
        name, url = item
        path, note = folder / name, folder / (name + ".source.json")
        if refresh or not (path.exists() and note.exists()):
            if offline:
                raise SourceError(f"missing cached source {name}. Run registry update first")
            log(f"downloading {url}")
            _fetch(url, path, note)
        return json.loads(note.read_text())

    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(one, files()))


def _fetch(url, path, note):
    try:
        request = urllib.request.Request(url, headers=AGENT)
        with urllib.request.urlopen(request, timeout=120) as reply:
            data = reply.read()
    except (OSError, HTTPException) as exc:
        raise SourceError(f"{url}: {exc}") from exc
    if data[:15].lstrip().lower().startswith((b"<!doctype", b"<html")):
        raise SourceError(f"{url}: received a web page instead of data")
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    partial = path.with_name(path.name + ".partial")
    partial.write_bytes(data)
    partial.replace(path)
    note.write_text(json.dumps({"file": path.name, "url": url, "retrieved_at": now,
                                "sha256": hashlib.sha256(data).hexdigest()}, indent=1))


def read_agencies(folder):
    """FBI agencies by ORI. An agency in several counties is listed under each of them."""
    agencies = {}
    for state in STATES:
        document = json.loads((folder / f"fbi_{state}.json").read_text())
        rows = [row for group in document.values() if isinstance(group, list) for row in group]
        if not rows or not {"ori", "agency_name", "agency_type_name", "counties"} <= set(rows[0]):
            raise SourceError(f"fbi_{state}.json: no agencies, or the format has changed")
        agencies.update((row["ori"], row) for row in rows)
    return agencies


def read_governments(folder):
    """Active counties, municipalities and townships from the Census Bureau's listing."""
    needed = {"CENSUS_ID_PID6", "UNIT_NAME", "UNIT_TYPE", "STATE", "WEB_ADDRESS", "POPULATION",
              "COUNTY_AREA_NAME", "POLITICAL_CODE_DESCRIPTION", "CITY", "ACTIVE"}
    with zipfile.ZipFile(folder / "census_governments.zip") as outer:
        books = [name for name in outer.namelist() if name.lower().endswith(".xlsx")]
        if len(books) != 1:
            raise SourceError(f"census_governments.zip: expected one workbook, found {books}")
        with outer.open(books[0]) as stream, zipfile.ZipFile(stream) as book:
            rows = _sheet(book, "General Purpose")
            header = next(rows)
            if not needed <= set(header):
                raise SourceError(f"Census columns missing: {sorted(needed - set(header))}")
            units = [dict(zip(header, row + [""] * (len(header) - len(row)))) for row in rows]
    return [unit for unit in units if unit["ACTIVE"] == "Y"]


def read_domains(folder):
    with open(folder / "dotgov_domains.csv", encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if not rows or not {"Domain name", "Domain type", "Organization name", "State"} <= set(rows[0]):
        raise SourceError("dotgov_domains.csv: empty, or the columns have changed")
    return rows


_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _sheet(book, name):
    """Yield the rows of a worksheet as lists of text."""
    strings = []
    if "xl/sharedStrings.xml" in book.namelist():
        for item in ET.fromstring(book.read("xl/sharedStrings.xml")).iter(_NS + "si"):
            strings.append("".join(text.text or "" for text in item.iter(_NS + "t")))
    links = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
    targets = {link.get("Id"): link.get("Target") for link in links}
    sheets = ET.fromstring(book.read("xl/workbook.xml")).iter(_NS + "sheet")
    found = [targets[sheet.get(_REL)] for sheet in sheets if sheet.get("name") == name]
    if not found:
        raise SourceError(f"worksheet {name!r} not found")
    target = found[0].lstrip("/")
    with book.open(target if target.startswith("xl/") else "xl/" + target) as stream:
        for _, node in ET.iterparse(stream):
            if node.tag != _NS + "row":
                continue
            row = []
            for cell in node.iter(_NS + "c"):
                column = 0
                for letter in re.match("[A-Z]+", cell.get("r")).group():
                    column = column * 26 + ord(letter) - 64
                value = cell.find(_NS + "v")
                text = "" if value is None else value.text or ""
                if cell.get("t") == "s" and text:
                    text = strings[int(text)]
                elif cell.get("t") == "inlineStr":
                    text = "".join(part.text or "" for part in cell.iter(_NS + "t"))
                row.extend([""] * (column - len(row)))
                row[column - 1] = text.strip()
            node.clear()
            yield row
