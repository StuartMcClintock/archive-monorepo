"""Open listed homepages once each, to find dead, moved and taken-over websites.

Census addresses can be years old. A lapsed domain can belong to anybody, so a site that answers is
not enough: the page title has to name the place as well. Uses curl, because the Python that comes
with macOS cannot speak TLS 1.3. Page text is untrusted and is only searched for its title.
"""

import datetime
import html
import json
import re
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor

from registry import match
from src.police_archive.network.ip_policy import is_public_address
from src.police_archive.network.url_policy import PolicyError, host_of, normalize_url

AGENT = "Mozilla/5.0 (compatible; link-check)"
_PLACEHOLDER = re.compile("maintenance|coming soon|for sale|not found|^index of", re.I)
MARK = "\n--registry-check--"


def variants(url):
    """Try the two common HTTPS spellings."""
    scheme, rest = url.split("://", 1)
    other = rest[4:] if rest.startswith("www.") else "www." + rest
    return [url, f"{scheme}://{other}"]


def fetch(url):
    """For the separate registry check command only. Pin a public address at every hop."""
    failed = (0, "", "")
    for _ in range(6):
        try:
            url = normalize_url(url)
            host = host_of(url)
            if not match.website(url):
                return failed
            answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except (PolicyError, OSError):
            return failed
        addresses = [answer[4][0] for answer in answers]
        if not addresses or not all(map(is_public_address, addresses)):
            return failed
        address = addresses[0]
        if ":" in address:
            address = f"[{address}]"
        command = ["curl", "--disable", "--silent", "--globoff", "--noproxy", "*",
                   "--resolve", f"{host}:443:{address}", "--max-time", "12", "--proto", "=https",
                   "--max-filesize", "5000000", "--user-agent", AGENT,
                   "--write-out", MARK + "%{http_code} %{redirect_url}", "--", url]
        done = subprocess.run(command, capture_output=True)
        if done.returncode:
            return failed
        body, _, result = done.stdout.decode("utf-8", "replace").rpartition(MARK)
        code, _, redirect = result.partition(" ")
        if not re.fullmatch("[0-9]{3}", code):
            return failed
        if int(code) not in (301, 302, 303, 307, 308):
            return int(code), url, body
        url = redirect
    return failed


def check(url, places, fetch=fetch):
    """Describe what a listed address leads to. `places` are names the title should contain."""
    result = {"checked_on": datetime.date.today().isoformat(), "status": "unreachable",
              "final_url": None, "title": None}
    for attempt in variants(url):
        status, final, body = fetch(attempt)
        site = match.website(final)
        if not status or not site or not final.startswith("https://"):
            continue
        refused = status in (401, 403, 429) or status >= 500
        if status != 200 and not refused:
            continue
        found = None if refused else re.search(r"<title[^>]*>(.*?)</title", body, re.S | re.I)
        title = " ".join(html.unescape(found.group(1)).split())[:200] if found else ""
        text = match.key(match.clean(title + " " + site[1].replace(".", " ")))
        named = any(match.key(place) in text for place in places if len(place) > 2)
        same = site[1].removeprefix("www.") == match.website(url)[1].removeprefix("www.")
        if not (named or same or site[1].endswith(".gov")):
            state = "elsewhere"  # Taken over, or a login page. Never a site to approve.
        elif refused:
            state = "refused"  # The collector may be refused too.
        else:
            real = named and not _PLACEHOLDER.search(title)
            state = "confirmed" if real else "unconfirmed"
        # A redirect can add a session or search query, which is no place to start from.
        return {**result, "status": state, "final_url": site[0].split("?")[0], "title": title}
    return result


def run(rows, path, log=print):
    """Check (url, places) pairs and merge the results into the JSON file at `path`."""
    results = json.loads(path.read_text()) if path.exists() else {}
    with ThreadPoolExecutor(48) as pool:
        for (url, _), result in zip(rows, pool.map(lambda row: check(*row), rows)):
            results[url] = result
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(results, indent=1, sort_keys=True))
    partial.replace(path)
    log(f"checked {len(rows)} websites")
