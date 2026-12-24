"""POST /infer: ask one subscription CLI for one answer. This container serves one provider and offers nothing else.

{"operation": "status"} says whether the CLI is installed and signed in with a subscription. {"operation": "complete", …} returns one answer.
No request can name a program, an option, a file or an address.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import Refused, log, serve  # noqa: E402
from inference.clis import CLIS, EFFORTS, MODEL_ID, Problem  # noqa: E402

FIELDS = {"operation", "provider", "model", "effort", "timeout_seconds", "system", "prompt"}
MAX_SYSTEM, MAX_PROMPT, MAX_SECONDS = 200_000, 8_000_000, 3600


def check(job, provider):
    """Return the arguments for CLI.complete, or refuse the request."""
    whole = isinstance(job.get("timeout_seconds"), int) and not isinstance(job.get("timeout_seconds"), bool)
    valid = (set(job) == FIELDS and job["provider"] == provider and isinstance(job["model"], str) and MODEL_ID.fullmatch(job["model"])
             and (job["effort"] is None or job["effort"] in EFFORTS) and whole and 1 <= job["timeout_seconds"] <= MAX_SECONDS
             and isinstance(job["system"], str) and len(job["system"]) <= MAX_SYSTEM and isinstance(job["prompt"], str) and len(job["prompt"]) <= MAX_PROMPT)
    if not valid:
        raise Refused("bad_request", "the request does not have the expected form", status=400)
    return job["model"], job["effort"], job["timeout_seconds"], job["system"], job["prompt"]


def handler(cli, jobs):
    def infer(_query, stream, length):
        try:
            job = json.loads(stream.read(length))
        except ValueError:
            job = None
        if not isinstance(job, dict):
            raise Refused("bad_request", status=400)
        try:
            if job == {"operation": "status"}:
                answer = cli.status() | {"jobs": jobs}
            elif job.get("operation") == "complete":
                answer = cli.complete(*check(job, cli.provider))
            else:
                raise Refused("bad_request", status=400)
        except Problem as problem:
            # Only the kind of problem is logged here. Prompts, answers and raw CLI output never are.
            log("problem", category=problem.category)
            return json.dumps({"error": {"category": problem.category, "detail": problem.detail, "halts": problem.halts}}).encode()
        log("answered", operation=job["operation"], seconds=answer.get("seconds"))
        return json.dumps({"ok": answer}).encode()
    return infer


if __name__ == "__main__":
    count = int(os.environ.get("JOBS", "1"))
    chosen = CLIS[os.environ["PROVIDER"]](os.environ["LOGIN_FOLDER"], os.environ["PROXY_URL"])
    serve("/infer", handler(chosen, count), jobs=count, max_body=20_000_000)
