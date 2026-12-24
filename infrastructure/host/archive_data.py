"""Lists pulls, and sets archives aside, brings them back or deletes them. Used by "archival data" and "archival pulls".

A pull is one collection run. Its ID starts with its date and time in UTC, and every archived file records the ID of the pull that
saved it. An archive that is set aside is named after its latest pull. Nothing here starts a program or uses the network.

Containers can write to the archives, so their contents are not trusted: links are never followed out of an archive.
"""
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from host_core import Refused

# What belongs together for each project, below /srv/archival/<project>. Quarantine stays: it is evidence, not part of an archive.
FOLDERS = {"police": ("archive",), "curriculum": ("data/archive", "data/state", "data/reports/collection")}
PULL = r"(\d{8}T\d{6}Z)-[0-9a-f]{8}"
TAG = r"\d{8}T\d{6}Z(-\d{1,3})?"
LIMIT = 64 * 1024 * 1024   # no summary or manifest comes near this


def _read(path, root):
    """The text of a file that really is inside root, or nothing."""
    try:
        real = path.resolve(strict=True)
        if not real.is_relative_to(root.resolve()) or not real.is_file() or real.stat().st_size > LIMIT:
            return ""
        return real.read_text(errors="replace")
    except OSError:
        return ""


def _objects(text):
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            yield value


def measure(*folders):
    """Number of files, and their size in bytes."""
    files = size = 0
    for folder in folders:
        for current, _, names in os.walk(folder):
            for name in names:
                files += 1
                size += os.lstat(os.path.join(current, name)).st_size
    return files, size


# ---------------------------------------------------------------- pulls
def pulls(archive):
    """Every police pull, oldest first: ID, time, status and totals."""
    found = []
    for folder in sorted((archive / "runs").glob("*")):
        match = re.fullmatch(PULL, folder.name)
        if match:
            summary = next(_objects(_read(folder / "summary.json", archive).replace("\n", " ")), {})
            totals = summary.get("totals")
            found.append({"id": folder.name, "at": datetime.strptime(match[1], "%Y%m%dT%H%M%SZ"),
                          "status": "finished" if summary.get("status") == "finished" else "not finished",
                          "totals": totals if isinstance(totals, dict) else {}})
    return found


def files_of(archive, pull):
    """What one pull saved, from the manifests. A later pull never changes these entries."""
    if not re.fullmatch(PULL, pull) or not (archive / "runs" / pull).is_dir():
        raise Refused(f"there is no pull {pull}. List them with: archival pulls police")
    entries = [entry for path in sorted(archive.glob("US/*/*/*/manifest.jsonl")) for entry in _objects(_read(path, archive)) if entry.get("run_id") == pull]
    return sorted(entries, key=lambda entry: str(entry.get("original_path")))


# ---------------------------------------------------------------- setting aside
class Data:
    def __init__(self, project, base):
        self.base, self.previous = base, base / "previous"
        self.names = FOLDERS[project]
        self.folders = [base / name for name in self.names]

    def aside(self):
        """Names of what was set aside, oldest first."""
        return sorted(path.name for path in self.previous.glob("*") if re.fullmatch(TAG, path.name) and path.is_dir())

    def find(self, tag):
        if tag not in self.aside():
            raise Refused(f"nothing named {tag} was set aside. There is: {', '.join(self.aside()) or 'nothing'}")
        return self.previous / tag

    def set_aside(self):
        """Move the current archive away, and leave an empty one with the same owner and permissions."""
        missing = [str(folder) for folder in self.folders if folder.is_symlink() or not folder.is_dir()]
        if missing:
            raise Refused(f"missing: {', '.join(missing)}. ./infra bootstrap creates it")
        if not measure(*self.folders)[0]:
            raise Refused("the archive is already empty")
        latest = pulls(self.folders[0])
        name = f"{latest[-1]['at'] if latest else datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        tag = next(option for option in (name, *(f"{name}-{n}" for n in range(2, 1000))) if not (self.previous / option).exists())
        self.previous.mkdir(mode=0o755, exist_ok=True)   # only root can enter /srv/archival anyway. The dashboard sees this folder
        for folder, relative in zip(self.folders, self.names):
            before, target = folder.stat(), self.previous / tag / relative
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            folder.rename(target)
            folder.mkdir()
            os.chown(folder, before.st_uid, before.st_gid)
            folder.chmod(before.st_mode & 0o7777)
        return tag

    def restore(self, tag):
        """Make an archive that was set aside the current one again. The current one must be empty."""
        source = self.find(tag)
        if measure(*self.folders)[0]:
            raise Refused("the current archive holds files. Set it aside or delete it first")
        for folder, relative in zip(self.folders, self.names):
            if (source / relative).is_dir():
                if folder.exists():
                    shutil.rmtree(folder)   # holds no file
                (source / relative).rename(folder)
        shutil.rmtree(source)

    def delete(self, tag):
        """Delete an archive that was set aside. It disappears from the list first, so an interruption leaves nothing half-deleted there."""
        source = self.find(tag)
        source.rename(self.previous / f".deleting-{tag}")
        self.clean()

    def clean(self):
        for leftover in self.previous.glob(".deleting-*"):
            shutil.rmtree(leftover)
