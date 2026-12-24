#!/usr/bin/env python3
"""Checks images/pins.conf and passes it to Docker Compose. Used by both projects, locally and on AWS.

  python3 images/pins.py check                      every digest is present and well formed
  eval "$(python3 ../images/pins.py env --shell)"   set the variables that compose.yaml needs, in this terminal

Reads one file and prints. It uses no network and no Docker, so it cannot tell whether a digest exists. Python 3.9 or later, standard library only.
"""
import argparse
import platform
import re
import sys
from pathlib import Path

PINS = Path(__file__).resolve().with_name("pins.conf")
# The official repository and the versions that the applications are written for. A change here needs a compatibility check, not only a new digest.
ALLOWED = {
    "PYTHON": ("python", r"3\.12\.[0-9]+-slim-bookworm"),
    "DEBIAN": ("debian", r"bookworm-[0-9]{8}-slim"),
    "NODE": ("node", r"24\.[0-9]+\.[0-9]+-bookworm-slim"),
    "CLAMAV_AMD64": ("clamav/clamav", r"1\.5\.[0-9]+(-[0-9]+)?_base"),
    "CLAMAV_ARM64": ("clamav/clamav-debian", r"1\.5\.[0-9]+(-[0-9]+)?_base"),
}
PLATFORMS = {"amd64": "amd64", "x86_64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
VARIABLES = [f"{name}_{part}" for name in ("PYTHON", "DEBIAN", "NODE", "CLAMAV") for part in ("IMAGE", "SHA256")]


class Problem(Exception):
    """The message is for the operator."""


def read_pins(text):
    """{name: (repository:version, 64 hex digits, or None if missing)}"""
    pins = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        name, _, value = line.rstrip().partition("=")
        if name not in ALLOWED:
            raise Problem(f"pins.conf, line {number}: {name!r} is not one of {', '.join(ALLOWED)}")
        if name in pins:
            raise Problem(f"pins.conf, line {number}: {name} is set twice")
        image, _, digest = value.partition("@")
        repository, versions = ALLOWED[name]
        if not re.fullmatch(re.escape(repository) + ":" + versions, image, re.ASCII):
            raise Problem(f"pins.conf, line {number}: {name} must be {repository} in an exact, supported version, not {image!r}")
        found = re.fullmatch(r"sha256:([0-9a-f]{64})", digest, re.ASCII)
        if not found and digest != "MISSING":
            raise Problem(f"pins.conf, line {number}: {name} needs @sha256: and 64 lowercase hex digits after {image}")
        pins[name] = (image, found.group(1) if found else None)
    absent = [name for name in ALLOWED if name not in pins]
    if absent:
        raise Problem(f"pins.conf lacks {', '.join(absent)}")
    digests = [digest for _, digest in pins.values() if digest]
    if len(set(digests)) != len(digests):
        raise Problem("pins.conf has the same digest for two images, so one of them is wrong")
    return pins


def select(pins, target="all"):
    """The pins for one platform, or all of them. Refuses if any of those has no digest."""
    chosen = {name: pin for name, pin in pins.items() if target == "all" or name.partition("_")[2].lower() in ("", target)}
    missing = [f"  {name}: docker buildx imagetools inspect {image}" for name, (image, digest) in chosen.items() if not digest]
    if missing:
        raise Problem("these images have no digest in images/pins.conf. Look each one up as images/README.md describes:\n" + "\n".join(missing))
    return chosen


def variables(pins, target):
    """What compose.yaml reads. It puts @sha256: between the two parts itself, so an image without a digest cannot be used."""
    values = {}
    for name, (image, digest) in select(pins, target).items():
        short = name.partition("_")[0]
        values[f"{short}_IMAGE"], values[f"{short}_SHA256"] = image, digest
    return values


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["check", "env"])
    parser.add_argument("--platform", choices=["all", "amd64", "arm64"], help="default: all for check, this computer for env")
    parser.add_argument("--file", default=PINS, help="another pins.conf")
    parser.add_argument("--shell", action="store_true", help="with env: print commands for eval")
    args = parser.parse_args(arguments)
    try:
        pins = read_pins(Path(args.file).read_text(encoding="utf-8"))
        if args.command == "check":
            for name, (image, digest) in select(pins, args.platform or "all").items():
                print(f"PASS  {name}: {image}@sha256:{digest}")
            return 0
        target = args.platform or PLATFORMS.get(platform.machine().lower())
        if target not in ("amd64", "arm64"):
            raise Problem("give --platform amd64 or --platform arm64")
        for name, value in variables(pins, target).items():
            print(f"export {name}={value}" if args.shell else f"{name}={value}")
        return 0
    except (Problem, OSError, UnicodeDecodeError) as problem:
        if args.shell:
            print(f"unset {' '.join(VARIABLES)}; false")   # so that eval fails too, and leaves no older pins behind
        print(f"error: {problem}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
