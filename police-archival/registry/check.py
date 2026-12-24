"""Open listed homepages once each, to find dead, moved and taken-over websites.

Census addresses can be years old. A lapsed domain can belong to anybody, so a site that answers is
not enough: the page title has to name the place as well. Uses curl, because the Python that comes
with macOS cannot speak TLS 1.3. Page text is untrusted and is only searched for its title.
"""

import datetime
import html
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

from registry import match, sources

AGENT = "Mozilla/5.0 (compatible; link-check)"
_PLACEHOLDER = re.compile("maintenance|coming soon|for sale|not found|^index of", re.I)
MARK = "\n--registry-check--"


def variants(url):
    """The address as listed, then with or without www, then over http, which may redirect."""
    scheme, rest = url.split("://", 1)
    other = rest[4:] if rest.startswith("www.") else "www." + rest
    return [url, f"{scheme}://{other}", f"http://{rest}"]


def fetch(url):
    """Return (HTTP status or 0, final URL, page text)."""
    command = ["curl", "--silent", "--location", "--max-redirs", "5", "--max-time", "12",
               "--proto", "=http,https", "--max-filesize", "5000000", "--user-agent", AGENT,
               "--write-out", MARK + "%{http_code} %{url_effective}", "--", url]
    output = subprocess.run(command, capture_output=True).stdout.decode("utf-8", "replace")
    body, _, result = output.rpartition(MARK)
    status, _, final = result.partition(" ")
    return int(status or 0), final, body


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


def names_state(text, state):
    """The state's name, or its code where an address would have it: "Reno, TX" or "TX 75462"."""
    if re.search(rf",\s*{state}\b|\b{state}\.?\s+\d{{5}}\b", text):
        return True
    before = "(?<!west )" if state == "VA" else ""
    return re.search(rf"{before}\b{sources.STATES[state]}\b", text, re.I) is not None


def verify(url, places, state, fetch=fetch):
    """As `check`, and whether the page names the state, because towns share names."""
    pages = []

    def keep(address):
        pages.append(fetch(address))
        return pages[-1]

    result = check(url, places, keep)
    body = re.sub(r"(?is)<(script|style)\b.*?</\1", " ", pages[-1][2] if pages else "")
    text = html.unescape(re.sub(r"<[^>]*>", " ", body))
    return {**result, "names_state": names_state(text, state)}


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
