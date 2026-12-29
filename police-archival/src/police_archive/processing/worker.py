"""One-shot extraction process: a fresh interpreter with resource limits for every document.

Usage: python -I -m police_archive.processing.worker <format> <input-file> <output-dir> [mode]

The mode is "preview" for only the start of a file, or "no-ocr" to leave scanned pages unread.
"""

from __future__ import annotations

import json
import resource
import sys
from pathlib import Path

from police_archive.models import FileFormat
from police_archive.processing.extract import extract
from police_archive.processing.protocol import MAX_OUTPUT_BYTES

CPU_SECONDS = 180
MEMORY_BYTES = 1_500_000_000
STATUS_FILE = "status.json"


def apply_limits() -> None:
    limits = [
        (resource.RLIMIT_CPU, CPU_SECONDS),
        (resource.RLIMIT_FSIZE, MAX_OUTPUT_BYTES),
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_NOFILE, 64),
    ]
    if sys.platform == "linux":
        limits += [(resource.RLIMIT_AS, MEMORY_BYTES), (resource.RLIMIT_NPROC, 0)]
    for kind, value in limits:
        _, hard = resource.getrlimit(kind)
        bounded = value if hard == resource.RLIM_INFINITY else min(value, hard)
        resource.setrlimit(kind, (bounded, bounded))


def main() -> None:
    file_format, source, output_dir = FileFormat(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    apply_limits()
    mode = sys.argv[4:]
    result = extract(
        file_format, source, output_dir,
        preview=mode == ["preview"], recognize=mode != ["no-ocr"],
    )
    (output_dir / STATUS_FILE).write_text(
        json.dumps(
            {"status": result.status, "detail": result.detail, "outputs": result.outputs}
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
