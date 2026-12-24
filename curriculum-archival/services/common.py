"""A very small HTTP server that hands each job to a separate process and ends that process if it takes too long."""
import json
import os
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Refused(Exception):
    def __init__(self, code, detail="", status=422):
        super().__init__(code)
        self.code, self.detail, self.status = code, detail, status


def log(event, **fields):
    print(json.dumps({"event": event, **fields}, default=str), file=sys.stderr, flush=True)


def run_worker(script, folder, seconds, max_answer=60_000_000):
    """Run a worker, which reads its job from `folder` and writes answer.json there."""
    process = subprocess.Popen([sys.executable, "-I", script, folder], stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        code = process.wait(seconds)
    except subprocess.TimeoutExpired:
        raise Refused("job_timeout", f"stopped after {seconds} seconds", 504) from None
    finally:
        try:  # also ends anything the worker started
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()
    path = os.path.join(folder, "answer.json")
    if code != 0 or not os.path.isfile(path):
        raise Refused("job_crashed", f"exit code {code}", 500)
    if os.path.getsize(path) > max_answer:
        raise Refused("answer_too_large")
    with open(path, "rb") as stream:
        return stream.read()


def serve(route, handle, jobs, max_body):
    """Answer GET /health and POST `route`. `handle(query, stream, length)` returns JSON as bytes."""
    slots = threading.BoundedSemaphore(jobs)

    class Handler(BaseHTTPRequestHandler):
        timeout = 120

        def do_GET(self):
            self.answer(*((200, b'{"ok": true}') if self.path == "/health" else (404, b'{"code": "not_found"}')))

        def do_POST(self):
            path, _, query = self.path.partition("?")
            length = self.headers.get("Content-Length", "")
            if path != route:
                return self.answer(404, b'{"code": "not_found"}')
            if not length.isdigit() or int(length) > max_body:
                self.close_connection = True
                return self.answer(413, b'{"code": "too_large"}')
            try:
                with slots:
                    self.answer(200, handle(query, self.rfile, int(length)))
            except Refused as error:
                log("refused", code=error.code, detail=error.detail)
                self.answer(error.status, json.dumps({"code": error.code, "detail": error.detail}).encode())
            except (BrokenPipeError, ConnectionError, TimeoutError):
                self.close_connection = True
            except Exception as error:
                log("error", error=repr(error)[:500])
                self.answer(500, b'{"code": "service_error"}')

        def answer(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    log("listening", route=route, jobs=jobs)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
