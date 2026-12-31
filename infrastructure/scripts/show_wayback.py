"""The status and Wayback Machine pages of the dashboard, from the record on this Mac. Only this computer can open it."""
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import dashboard  # noqa: E402


def status(_archive, _query):
    return "Status", dashboard.wayback_job(dashboard.submissions(), dashboard.noted_progress(), dashboard.START_WAYBACK, "this Mac") + (
        '<section><p class="soft">For the collector too: ./infra dashboard</p></section>'), True


def server(data, port):
    """`data` is police-archival/data."""
    (data / "archive").mkdir(parents=True, exist_ok=True)   # Every page looks for it. There is nothing in it here.
    dashboard.BASE = data
    dashboard.START_WAYBACK = "./infra wayback run"
    dashboard.PAGES = {"/status": status, "/wayback": dashboard.PAGES["/wayback"]}
    return dashboard.Server(socket.create_server(("127.0.0.1", port)))


if __name__ == "__main__":
    try:
        ready = server(Path(sys.argv[1]), int(sys.argv[2]))
    except OSError as problem:
        sys.exit(f"error: {problem}. Is it open in another window already?")
    print(f"Open this in your browser:  http://localhost:{sys.argv[2]}/status\nCtrl+C ends it, and nothing else")
    try:
        ready.serve_forever()
    except KeyboardInterrupt:
        pass
