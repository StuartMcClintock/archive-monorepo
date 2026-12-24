"""Download source files once, recording where and when each one came from."""
import datetime
import hashlib
import json
import os
import re
import urllib.request

AGENT = {"User-Agent": "Mozilla/5.0 (compatible; dataset-fetcher)"}


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch(url, folder, log=print):
    """Download url into folder unless already there; return its provenance."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, url.rsplit("/", 1)[1])
    note = path + ".source.json"
    if os.path.exists(path) and os.path.exists(note):
        with open(note) as stream:
            return dict(json.load(stream), path=path)
    log(f"downloading {url}")
    partial = path + ".partial"
    with urllib.request.urlopen(urllib.request.Request(url, headers=AGENT), timeout=120) as reply:
        modified = reply.headers.get("Last-Modified")
        expected = reply.headers.get("Content-Length")
        with open(partial, "wb") as out:
            for block in iter(lambda: reply.read(1 << 20), b""):
                out.write(block)
    size = os.path.getsize(partial)
    if expected and int(expected) != size:
        raise IOError(f"{url}: received {size} of {expected} bytes")
    with open(partial, "rb") as stream:
        if stream.read(15).lstrip().lower().startswith((b"<!doctype", b"<html")):
            raise IOError(f"{url}: received a web page instead of a data file")
    os.replace(partial, path)
    return describe(path, url, modified)


def describe(path, url, modified=None):
    """Write and return the provenance note for a file that is already on disk."""
    note = {"url": url, "retrieved_at": now(), "remote_modified": modified,
            "bytes": os.path.getsize(path), "sha256": sha256(path)}
    with open(path + ".source.json", "w") as stream:
        json.dump(note, stream, indent=2)
    return dict(note, path=path)


def check_updates(known_urls):
    """Compare NCES's current file listings with the manifest. Returns data-file URLs not in it."""
    def get(url):
        with urllib.request.urlopen(urllib.request.Request(url, headers=AGENT), timeout=60) as reply:
            return reply.read().decode("utf-8", "replace")

    base = "https://nces.ed.gov/ccd/datatables/api/"
    years = [y for y in json.loads(get(base + "Lookup/"))["schoolYears"] if y["id"]]
    newest = max(years, key=lambda y: int(y["schoolYearShort"]))
    listing = get(f"{base}File/2/0/{newest['id']}/0/0/0")
    found = set(re.findall(r'"fileURL": "([^"]+/ccd_(?:sea_029|lea_029|sch_029|sch_129|sch_052)_[^"]+\.zip)"', listing))
    page = get("https://nces.ed.gov/programs/edge/Geographic/SchoolLocations")
    for kind in ("PUBLICSCH", "PUBLICLEA", "PRIVATESCH"):
        links = re.findall(rf'href="(/programs/edge/data/EDGE_GEOCODE_{kind}_(\d\d)_?(\d\d)\.zip)"', page)
        found.add("https://nces.ed.gov" + max(links, key=lambda link: link[1])[0])
    return newest["name"], sorted(found - set(known_urls))
