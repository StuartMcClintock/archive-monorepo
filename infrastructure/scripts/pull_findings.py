"""Transfer police finder results, verification reports, scout maps or the record of submissions to the Wayback Machine over a Session Manager terminal, without printing website text."""
import base64
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import sys
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

NAME = r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.json"
LIMIT = 64 * 1024 * 1024
LIST_LIMIT = 1024 * 1024 * 1024   # The list of addresses. Of all departments it will have millions, with about 180 bytes each.
FINGERPRINTS = "wayback-fingerprints.jsonl"   # In police-archival/, and meant to be committed.
MAP_NAME = r"[a-z0-9][a-z0-9-]{1,62}\.json"   # the department ID
REMOTE = {"results": "/srv/archival/police/finder/results", "checks": "/srv/archival/police/verifications",
          "maps": "/srv/archival/police/archive/maps", "submissions": "/srv/archival/police/wayback", "addresses": "/srv/archival/police/archive"}

REVIEWS = "/srv/archival/police/reviews"   # What review-call-logs found out. The list for this Mac takes the verdicts along.

# No installation on the instance. Only regular result files, never logs, links or arbitrary paths.
# Each line is ASCII so the terminal can translate newlines without changing the original bytes.
EXPORT = r"""
import base64, gzip, hashlib, os, re, stat, sys
folder, pattern, limit = sys.argv[1:]
os.chdir(folder)
names = sorted(name for name in os.listdir() if name.endswith((".json", ".jsonl")) and name != "progress.json")   # The Wayback job's note for the dashboard.
print("FINDER", len(names))
for name in names:
    if not re.fullmatch(pattern, name):
        sys.exit("unexpected finder filename")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > int(limit):
            sys.exit("unsafe finder file")
        data = f.read(int(limit) + 1)
    if len(data) != info.st_size:
        sys.exit("finder file changed")
    print(name, hashlib.sha256(data).hexdigest(), base64.b64encode(gzip.compress(data)).decode())
print("END-FINDER")
"""


# One file for ./infra wayback, with only what a submission needs. The job must not run in two places, because then the record would split.
EXPORT_ADDRESSES = r"""
import base64, glob, gzip, hashlib, json, os, subprocess, sys
os.chdir(sys.argv[1])
jobs = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, check=True).stdout
if "archival-wayback-police-" in jobs:
    print("WAYBACK-RUNNING")
    sys.exit()
def read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8", errors="replace") as f:
        return f.read()
def objects(texts):
    for text in texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            yield value
try:
    verdicts = {r["sha256"]: {n: r[n] for n in ("verdict", "rules")} for r in objects(read(sys.argv[2] + "/verdicts.jsonl").splitlines()) if {"sha256", "verdict", "rules"} <= r.keys()}
except OSError:
    verdicts = {}   # no call log was reviewed
found = {}
for folder in sorted(glob.glob("US/*/*")):
    try:
        noted = [e for e in json.loads(read(folder + "/left-out.json"))["files"].values() if isinstance(e, dict)]
    except (OSError, ValueError, KeyError, AttributeError):
        noted = []
    saved = [e for path in sorted(glob.glob(folder + "/*/manifest.jsonl")) for e in objects(read(path).splitlines())]
    pick = lambda entries, *names: [{n: e[n] for n in names if e.get(n) is not None} for e in entries]
    found[os.path.basename(folder)] = {"noted": pick(noted, "url", "classification", "why"), "saved": pick(saved, "source_url", "version", "classification", "sha256", "size")}
    for entry in found[os.path.basename(folder)]["saved"]:
        if entry.get("sha256") in verdicts:
            entry["review"] = verdicts[entry["sha256"]]
data = json.dumps({"schema_version": 1, "departments": found}, separators=(",", ":")).encode()
print("FINDER 1")
print("addresses.json", hashlib.sha256(data).hexdigest(), base64.b64encode(gzip.compress(data)).decode())
print("END-FINDER")
"""


def parameters(what="results"):
    if what == "addresses":
        return json.dumps({"command": [shlex.join(["sudo", "-n", "/usr/bin/python3", "-I", "-c", EXPORT_ADDRESSES, REMOTE[what], REVIEWS])]})
    command = shlex.join(["sudo", "-n", "/usr/bin/python3", "-I", "-c", EXPORT, REMOTE[what], _pattern(what), str(LIMIT)])
    return json.dumps({"command": [command]})


def _pattern(what):
    return {"maps": MAP_NAME, "submissions": r"submissions\.jsonl", "addresses": r"addresses\.json"}.get(what, NAME)


def _verify_map(name, doc):
    if (not isinstance(doc, dict) or doc.get("schema_version") != 1 or doc.get("department_id") != name[:-5]
            or not all(isinstance(doc.get(key), str) for key in ("status", "model", "scouted_at"))
            or not all(isinstance(doc.get(key), list) for key in ("documents", "outside_hosts"))):
        raise ValueError(f"{name} is not the map of this department")
    return len(doc["documents"]), len(doc["outside_hosts"])


def _newer_map(data, target):
    """The scout can look at a department again. Then the later map replaces the copy on this Mac."""
    try:
        return json.loads(data)["scouted_at"] > json.loads(target.read_bytes())["scouted_at"]
    except (ValueError, KeyError, TypeError):
        return False


def _count_submissions(data):
    """(addresses, those that were not in the Wayback Machine before). Once new, an address stays so, also if a later version is submitted."""
    first = {}
    for line in data.decode("utf-8").splitlines():
        try:
            doc = json.loads(line)
            first[doc["url"]] = first.get(doc["url"]) or (doc.get("status") == "saved" and doc.get("first_copy_before") == "none")
        except (ValueError, TypeError, KeyError, AttributeError):
            continue   # a line that a crash cut off
    if data and not first:
        raise ValueError("submissions.jsonl has no submissions")
    return len(first), sum(first.values())


def add_fingerprint(record, path):
    """Note the SHA-256 of the record, which is public once it is pushed, while the record itself is not. The record only grows,
    so each line can be checked for good against its first `bytes` bytes. Returns whether there is something new to commit."""
    data = record.read_bytes()
    known = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    for line in known:
        if len(data) < line["bytes"] or hashlib.sha256(data[:line["bytes"]]).hexdigest() != line["sha256"]:
            raise ValueError(f"the record does not continue the one of {line['at']} in {path.name}. Nothing was added")
    if not data or known and known[-1]["bytes"] == len(data):
        return False
    addresses, new = _count_submissions(data)
    line = {"at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "addresses": addresses, "new_to_wayback": new}
    with path.open("a") as handle:
        handle.write(json.dumps(line) + "\n")
    return True


def _is_newer(what, data, target):
    """The record of submissions only ever grows, so a newer one starts with everything that is here already."""
    return what == "addresses" or (data.startswith(target.read_bytes()) if what == "submissions" else what == "maps" and _newer_map(data, target))


def verify_file(name, digest, payload, what="results"):
    limit = LIST_LIMIT if what == "addresses" else LIMIT
    with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(payload, validate=True))) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"{name} failed checksum or size verification")
    if what == "submissions":
        return data, *_count_submissions(data)
    doc = json.loads(data.decode("utf-8"))
    if what == "addresses":
        if not isinstance(doc, dict) or doc.get("schema_version") != 1 or not isinstance(doc.get("departments"), dict) or not doc["departments"]:
            raise ValueError("this is not a list of addresses")
        return data, sum(len(files["noted"]) + len(files["saved"]) for files in doc["departments"].values()), len(doc["departments"])
    if what == "maps":
        return data, *_verify_map(name, doc)
    checks = what == "checks"
    if (not isinstance(doc, dict) or doc.get("schema_version") != 1 or doc.get("run_id") != name[:-5]
            or not isinstance(doc.get("checks" if checks else "proposals"), list)):
        raise ValueError(f"wrong file type or run: {name}")
    if checks:
        if not re.fullmatch("[a-f0-9]{64}", str(doc.get("source_sha256"))):
            raise ValueError(f"missing source checksum: {name}")
        return data, len(doc["checks"]), 0
    if (not isinstance(doc.get("model"), str)
            or not isinstance(doc.get("not_found"), list)):
        raise ValueError(f"{name} is not a finder result for this run")
    for item in doc["proposals"]:
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str) for key in ("ori", "url", "evidence_url")):
            raise ValueError(f"{name} contains an invalid proposal")
    for item in doc["not_found"]:
        if not isinstance(item, dict) or not isinstance(item.get("ori"), str):
            raise ValueError(f"{name} contains an invalid not_found entry")
    return data, len(doc["proposals"]), len(doc["not_found"])


def receive(stream, destination, what="results"):
    # Session Manager adds a greeting and a goodbye. Require a complete, counted transfer between them.
    for line in stream:
        if line.strip() == b"WAYBACK-RUNNING":
            raise ValueError("a Wayback job is running on the instance, and only one place may submit. There: sudo archival stop-jobs")
        header = re.fullmatch(rb"FINDER ([0-9]+)", line.strip())
        if header:
            break
    else:
        raise ValueError("no finder output received. Check the results directory and Session Manager access")
    count = int(header[1])
    destination.mkdir(parents=True, exist_ok=True)
    saved, replaced, proposals, missing = [], [], 0, 0
    seen = set()
    with tempfile.TemporaryDirectory(dir=destination) as staging:
        for _ in range(count):
            parts = stream.readline(2 * (LIST_LIMIT if what == "addresses" else LIMIT)).strip().split()
            if len(parts) != 3 or not re.fullmatch(_pattern(what).encode(), parts[0]):
                raise ValueError("invalid or incomplete finder transfer")
            name = parts[0].decode()
            if name in seen:
                raise ValueError(f"duplicate result {name}")
            seen.add(name)
            data, found, absent = verify_file(name, parts[1].decode("ascii"), parts[2], what)
            proposals += found
            missing += absent
            target = destination / name
            if target.is_symlink():
                raise ValueError(f"unsafe local link: {name}")
            if target.exists():
                if target.is_file() and target.stat().st_size == len(data) and target.read_bytes() == data:
                    continue
                if what == "submissions" and data and target.is_file() and target.read_bytes().startswith(data):
                    print("Your copy of the record goes further than the one on the instance, so it is kept.")
                    continue
                if not target.is_file() or not _is_newer(what, data, target):
                    raise ValueError(f"local copy differs: {name}. Move it aside and retry")
                (Path(staging) / name).write_bytes(data)
                replaced.append(name)
                continue
            (Path(staging) / name).write_bytes(data)
            saved.append(name)
        if stream.readline().strip() != b"END-FINDER":
            raise ValueError("incomplete finder transfer. Retry the download")
        for name in saved:
            # Atomic publication, even if another pull has created the same file in the meantime.
            os.link(Path(staging) / name, destination / name)
        for name in replaced:
            os.replace(Path(staging) / name, destination / name)
    newer = f"{len(replaced)} replaced by a newer { {'submissions': 'record', 'addresses': 'list'}.get(what, 'map')}, " if replaced else ""
    print(f"Verified {count} files ({len(saved)} new, {newer}{count - len(saved) - len(replaced)} unchanged) in {destination}")
    if what == "submissions":
        print(f"{proposals} addresses, {missing} of them not in the Wayback Machine before.")
        return count
    if what == "addresses":
        print(f"{proposals} addresses of {missing} departments.")
        return
    if what == "maps":
        print(f"{proposals} series of records, {missing} notes on outside websites. The registry is unchanged.")
        return
    if what == "checks":
        print(f"{proposals} website checks. The registry is unchanged.")
        return
    print(f"{proposals} proposals, {missing} not found across all runs. The registry is unchanged.")


def publish_fingerprint(folder):
    path = folder.parents[1] / FINGERPRINTS
    if not add_fingerprint(folder / "submissions.jsonl", path):
        return print("The fingerprint of the record is noted already.")
    branch = f"wayback-fingerprint-{datetime.now(timezone.utc):%Y%m%d-%H%M}"
    print(f"Added the fingerprint of the record to {path}\nIt proves something from the day it is on GitHub. To publish it:\n"
          f"  git switch -c {branch}\n  git add police-archival/{FINGERPRINTS}\n  git commit -m 'Add a fingerprint of the Wayback Machine record'\n  git push -u origin {branch}")


if __name__ == "__main__":
    what = sys.argv.pop()[2:] if sys.argv[-1] in ("--checks", "--maps", "--submissions", "--addresses") else "results"
    if sys.argv[1:] == ["parameters"]:
        print(parameters(what))
    elif len(sys.argv) == 3 and sys.argv[1] == "verify":
        try:
            folder = Path(sys.argv[2])
            if receive(sys.stdin.buffer, folder, what) and what == "submissions":
                publish_fingerprint(folder)
        except (OSError, EOFError, ValueError, RecursionError, zlib.error) as exc:
            sys.exit(f"error: {exc}")
    elif len(sys.argv) == 3 and sys.argv[1] == "fingerprint":
        try:
            publish_fingerprint(Path(sys.argv[2]))
        except (OSError, ValueError) as exc:
            sys.exit(f"error: {exc}")
    else:
        sys.exit("usage: ./infra pull-findings police [--checks|--maps|--submissions]")
