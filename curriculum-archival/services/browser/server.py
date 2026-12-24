"""POST /render {"url": …, "clicks": […]}: open one page in a fresh browser and return its HTML."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import Refused, run_worker, serve  # noqa: E402

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker.py")
SECONDS = int(os.environ.get("JOB_SECONDS", "100"))


def render(_query, stream, length):
    try:
        job = json.loads(stream.read(length))
        url, clicks = job["url"], job.get("clicks", [])
        valid = isinstance(url, str) and isinstance(clicks, list) and len(clicks) <= 4 and all(isinstance(c, str) and len(c) <= 200 for c in clicks)
    except (ValueError, KeyError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise Refused("bad_request", status=400)
    with tempfile.TemporaryDirectory() as folder:
        with open(os.path.join(folder, "job.json"), "w") as out:
            json.dump({"url": url, "clicks": clicks}, out)
        return run_worker(WORKER, folder, SECONDS)


if __name__ == "__main__":
    serve("/render", render, jobs=int(os.environ.get("JOBS", "2")), max_body=20_000)
