"""Render one page. Runs once per request, so nothing carries over from one site to the next.

Chromium keeps its own sandbox. Every request goes through the egress proxy, and is checked here first. Chromium
follows redirects without asking this code, so for those the proxy is what refuses private addresses.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from archiver.netguard import BlockedURL, check_url  # noqa: E402  (the image contains only this file of the package)
from playwright.sync_api import Error, TimeoutError as Timeout, sync_playwright  # noqa: E402

PROXY = os.environ["PROXY_URL"]
USER_AGENT_NOTE = os.environ.get("USER_AGENT_NOTE", "curriculum-archiver/0.1")
MAX_HTML = 10_000_000
MAX_REQUESTS = 500
SKIPPED = {"image", "media", "font"}


def render(url, clicks):
    notes, offered, count = [], [], 0
    url = check_url(url)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, chromium_sandbox=True, proxy={"server": PROXY},
            args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--disable-quic", "--dns-prefetch-disable"])
        try:
            plain = browser.new_context()
            agent = plain.new_page().evaluate("navigator.userAgent").replace("HeadlessChrome", "Chrome")
            plain.close()
            context = browser.new_context(accept_downloads=False, service_workers="block", permissions=[], locale="en-US",
                                          viewport={"width": 1280, "height": 1600}, user_agent=f"{agent} (compatible; {USER_AGENT_NOTE})")
            context.set_default_timeout(10_000)

            def guard(route):
                nonlocal count
                request = route.request
                count += 1
                try:
                    check_url(request.url)
                except BlockedURL as error:
                    notes.append(f"blocked: {error}")
                    return route.abort("blockedbyclient")
                form = request.is_navigation_request() and request.method != "GET"
                if count > MAX_REQUESTS or form or request.resource_type in SKIPPED:
                    return route.abort("blockedbyclient")
                route.continue_()

            context.route("**/*", guard)
            context.route_web_socket("**/*", lambda socket: socket.close())
            page = context.new_page()
            page.on("download", lambda download: offered.append(download.url))

            def popup(other):
                if other != page:
                    offered.append(other.url)
                    other.close()

            context.on("page", popup)
            status = None
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=40_000)
                status = response.status if response else None
            except Timeout:
                notes.append("the page did not finish loading")
            except Error as error:
                if not offered:  # an address that starts a download also ends up here
                    return {"code": "page_failed", "detail": str(error).splitlines()[0][:200]}
            settle(page)
            for _ in range(4):  # lists that load as one scrolls
                page.mouse.wheel(0, 4000)
                page.wait_for_timeout(300)
            for text in clicks:
                notes.append(click(page, text))
                settle(page)
            html = page.content()
            if len(html) > MAX_HTML:
                return {"code": "too_large", "detail": "the rendered page is over 10 MB"}
            final = url if page.url == "about:blank" else page.url
            return {"final_url": final, "status": status, "title": page.title()[:300], "html": html,
                    "downloads": [u for u in dict.fromkeys(offered) if u.startswith("http")][:50], "notes": list(dict.fromkeys(notes))[:20]}
        finally:
            browser.close()


def settle(page):
    try:
        page.wait_for_load_state("networkidle", timeout=8_000)
    except Error:
        pass


def click(page, text):
    for target in (page.get_by_role("button", name=text), page.get_by_role("tab", name=text), page.get_by_role("link", name=text), page.get_by_text(text)):
        try:
            if target.count():
                target.first.click(timeout=5_000)
                return f"clicked {text!r}"
        except Error:
            continue
    return f"could not click {text!r}"


if __name__ == "__main__":
    folder = sys.argv[1]
    with open(os.path.join(folder, "job.json")) as stream:
        job = json.load(stream)
    started = time.monotonic()
    try:
        answer = render(job["url"], job["clicks"])
    except BlockedURL as error:
        answer = {"code": "blocked_url", "detail": str(error)}
    except Error as error:
        answer = {"code": "browser_failed", "detail": (str(error).splitlines() or [""])[0][:200]}
    answer["seconds"] = round(time.monotonic() - started, 1)
    with open(os.path.join(folder, "answer.json"), "w") as out:
        json.dump(answer, out)
