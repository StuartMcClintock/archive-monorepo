"""Transfer police finder JSON over a Session Manager terminal, without printing website text."""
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
from pathlib import Path

NAME = r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.json"
LIMIT = 64 * 1024 * 1024
REMOTE = "/srv/archival/police/finder/results"

# No installation on the instance. Only regular result files, never logs, links or arbitrary paths.
# Each line is ASCII so the terminal can translate newlines without changing the original bytes.
EXPORT = r"""
import base64, gzip, hashlib, os, re, stat, sys
folder, pattern, limit = sys.argv[1:]
os.chdir(folder)
names = sorted(name for name in os.listdir() if name.endswith(".json"))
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


def parameters(checks=False):
    folder = "/srv/archival/police/verifications" if checks else REMOTE
    command = shlex.join(["sudo", "-n", "/usr/bin/python3", "-I", "-c", EXPORT, folder, NAME, str(LIMIT)])
    return json.dumps({"command": [command]})


def verify_file(name, digest, payload, checks=False):
    with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(payload, validate=True))) as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"{name} failed checksum or size verification")
    doc = json.loads(data.decode("utf-8"))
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


def receive(stream, destination, checks=False):
    # Session Manager adds a greeting and a goodbye. Require a complete, counted transfer between them.
    for line in stream:
        header = re.fullmatch(rb"FINDER ([0-9]+)", line.strip())
        if header:
            break
    else:
        raise ValueError("no finder output received. Check the results directory and Session Manager access")
    count = int(header[1])
    destination.mkdir(parents=True, exist_ok=True)
    saved, proposals, missing = [], 0, 0
    seen = set()
    with tempfile.TemporaryDirectory(dir=destination) as staging:
        for _ in range(count):
            parts = stream.readline(2 * LIMIT).strip().split()
            if len(parts) != 3 or not re.fullmatch(NAME.encode(), parts[0]):
                raise ValueError("invalid or incomplete finder transfer")
            name = parts[0].decode()
            if name in seen:
                raise ValueError(f"duplicate result {name}")
            seen.add(name)
            data, found, absent = verify_file(name, parts[1].decode("ascii"), parts[2], checks)
            proposals += found
            missing += absent
            target = destination / name
            if target.is_symlink():
                raise ValueError(f"unsafe local link: {name}")
            if target.exists():
                if not target.is_file() or target.stat().st_size != len(data) or target.read_bytes() != data:
                    raise ValueError(f"local copy differs: {name}. Move it aside and retry")
                continue
            (Path(staging) / name).write_bytes(data)
            saved.append(name)
        if stream.readline().strip() != b"END-FINDER":
            raise ValueError("incomplete finder transfer. Retry the download")
        for name in saved:
            # Atomic publication, even if another pull has created the same file in the meantime.
            os.link(Path(staging) / name, destination / name)
    print(f"Verified {count} files ({len(saved)} new, {count - len(saved)} unchanged) in {destination}")
    if checks:
        print(f"{proposals} website checks. The registry is unchanged.")
        return
    print(f"{proposals} proposals, {missing} not found across all runs. The registry is unchanged.")


if __name__ == "__main__":
    checks = sys.argv[-1] == "--checks"
    if checks:
        sys.argv.pop()
    if sys.argv[1:] == ["parameters"]:
        print(parameters(checks))
    elif len(sys.argv) == 3 and sys.argv[1] == "verify":
        try:
            receive(sys.stdin.buffer, Path(sys.argv[2]), checks)
        except (OSError, EOFError, ValueError, RecursionError, zlib.error) as exc:
            sys.exit(f"error: {exc}")
    else:
        sys.exit("usage: ./infra pull-findings police")
