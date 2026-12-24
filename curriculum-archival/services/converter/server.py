"""POST /convert?type=pdf with the file as the body: return its text as Markdown and structured JSON.

This container has no network route out. Each file is handled by its own process with limits on time and file size.
"""
import os
import sys
import tempfile
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import Refused, run_worker, serve  # noqa: E402

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker.py")
SECONDS = int(os.environ.get("JOB_SECONDS", "600"))
TYPES = {"pdf", "docx", "xlsx", "pptx", "doc", "xls", "ppt", "odt", "rtf", "html", "csv", "txt", "png", "jpg", "tiff"}


def convert(query, stream, length):
    kind = parse_qs(query).get("type", [""])[0]
    if kind not in TYPES:
        raise Refused("unsupported_type", status=400)
    with tempfile.TemporaryDirectory() as folder:
        with open(os.path.join(folder, f"input.{kind}"), "wb") as out:
            while length:
                chunk = stream.read(min(length, 1 << 20))
                if not chunk:
                    raise Refused("incomplete_upload", status=400)
                out.write(chunk)
                length -= len(chunk)
        return run_worker(WORKER, folder, SECONDS)


if __name__ == "__main__":
    serve("/convert", convert, jobs=int(os.environ.get("JOBS", "1")), max_body=int(os.environ.get("MAX_FILE_BYTES", "104857600")))
