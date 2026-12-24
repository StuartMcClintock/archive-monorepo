from __future__ import annotations

import unittest

from police_archive.agent.relevance import looks_relevant, out_of_scope
from police_archive.fetch.html import mask_sensitive, parse_page
from police_archive.network.robots import parse_robots
from police_archive.network.throttle import HostThrottle, parse_retry_after

BASE = "https://pd.example/records/"


class HtmlTests(unittest.TestCase):
    def test_links_headings_and_resolution(self) -> None:
        page = parse_page(
            b"<h2>2021</h2><a href='jan log.pdf'>January</a><a href='#top'>Top</a>"
            b"<a href='javascript:x()'>JS</a><a href='http://pd.example/old.csv'>Old</a>"
            b"<a href='//cdn.example/x.pdf'>CDN</a><iframe src='https://viewer.example/v'></iframe>"
            b"<a href='https://user:pw@pd.example/'>creds</a><a href='ftp://pd.example/x'>ftp</a>",
            BASE,
        )
        self.assertEqual(
            [(link.url, link.kind) for link in page.links],
            [
                ("https://pd.example/records/jan%20log.pdf", "document"),
                ("https://pd.example/old.csv", "document"),
                ("https://cdn.example/x.pdf", "document"),
                ("https://viewer.example/v", "page_or_unknown"),
            ],
        )
        self.assertEqual(page.links[0].heading, "2021")

    def test_table_bodies_never_reach_the_excerpt(self) -> None:
        page = parse_page(
            b"<body><p>Log</p><table><tr><th>Caller</th></tr><tr><td>Pat Placeholder</td></tr>"
            b"</table></body>",
            BASE,
        )
        self.assertNotIn("Placeholder", page.excerpt)
        self.assertIn("table with 2 rows; column headers: Caller", page.excerpt)

    def test_page_flags(self) -> None:
        shell = parse_page(b"<html><body><div id=app></div><script src=a.js></script>", BASE)
        self.assertTrue(shell.requires_javascript)
        self.assertTrue(parse_page(b"<input type='PASSWORD'>", BASE).login_form)

    def test_masking(self) -> None:
        masked = mask_sensitive(
            "Call 555-555-0142, a@b.example, 123 Fictional St, 100 block of Oak Ave"
        )
        for secret in ("0142", "a@b", "123 Fictional", "Oak"):
            self.assertNotIn(secret, masked)


class RelevanceTests(unittest.TestCase):
    def test_scope(self) -> None:
        self.assertEqual(out_of_scope("Arrest Log", "arrests-2023.pdf"), "excluded_record_type")
        self.assertEqual(out_of_scope("Live Dispatch Feed"), "live_or_audio_source")
        self.assertEqual(out_of_scope("Real-time active calls"), "live_or_audio_source")
        self.assertIsNone(out_of_scope("Calls and Arrests Daily Log"))
        self.assertIsNone(out_of_scope("Download CSV", "x.csv", "Calls for Service 2020"))
        self.assertTrue(looks_relevant("CAD export", "cad_2020.csv"))
        self.assertFalse(looks_relevant("Parking map"))


class RobotsTests(unittest.TestCase):
    def test_groups_wildcards_and_precedence(self) -> None:
        policy = parse_robots(
            "User-agent: other\nDisallow: /\n\nUser-agent: *\nDisallow: /private\n"
            "Allow: /private/logs\nDisallow: /*.pdf$\nCrawl-delay: 7\n",
            "police-archive/0.1",
        )
        self.assertFalse(policy.allows("https://pd.example/private/x"))
        self.assertTrue(policy.allows("https://pd.example/private/logs/1"))
        self.assertFalse(policy.allows("https://pd.example/a/b.pdf"))
        self.assertTrue(policy.allows("https://pd.example/a/b.pdf?download=1"))
        self.assertEqual(policy.crawl_delay, 7)

    def test_specific_group_replaces_the_wildcard_group(self) -> None:
        text = (
            "User-agent: police-archive\nUser-agent: x\nDisallow: /no\n\n"
            "User-agent: *\nDisallow: /"
        )
        policy = parse_robots(text, "police-archive/0.1")
        self.assertTrue(policy.allows("https://pd.example/yes"))
        self.assertFalse(policy.allows("https://pd.example/no"))
        self.assertTrue(parse_robots("", "x").allows("https://pd.example/"))


class ThrottleTests(unittest.IsolatedAsyncioTestCase):
    async def test_spaces_requests_per_host(self) -> None:
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        throttle = HostThrottle(clock=lambda: 100.0, sleep=sleep)
        for host in ("a", "a", "b", "a"):
            await throttle.wait(host, 2.0)
        self.assertEqual(slept, [2.0, 4.0])
        throttle.defer("b", 30)
        await throttle.wait("b", 2.0)
        self.assertEqual(slept[-1], 30)

    def test_retry_after(self) -> None:
        self.assertEqual(parse_retry_after("17"), 17.0)
        self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), 0.0)
        self.assertIsNone(parse_retry_after("soon"))


if __name__ == "__main__":
    unittest.main()
