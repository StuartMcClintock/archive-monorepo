from __future__ import annotations

import unittest

from police_archive.agent.relevance import looks_relevant, out_of_scope
from police_archive.fetch.html import ParsedLink, mask_sensitive, parse_page
from police_archive.models import Category
from police_archive.network.robots import parse_robots
from police_archive.network.throttle import HostThrottle, parse_retry_after

BASE = "https://pd.example/records/"


class HtmlTests(unittest.TestCase):
    def test_a_page_that_is_one_big_table_row(self) -> None:
        """Every link would get the first date of the page."""
        def meeting(day: int) -> str:
            return (f"<div><a href='/m/{day}'>Jan {day}, 2024 8:30 AM</a>"
                    f"<div><a href='/a/{day}.pdf'>Agenda</a> <a href='/n/{day}.pdf'>Minutes</a>"
                    "</div></div>")
        for days, crowded in ((range(4, 9), True), (range(4, 6), False)):
            page = parse_page(
                ("<table><tr><td>From 1/1/2024 to 12/31/2024 <a href='/x'>2023</a>"
                 + "".join(map(meeting, days)) + "</td></tr></table>").encode(),
                "https://pd.example/", "text/html")
            rows = {link.url.rsplit("/", 2)[-1]: link.row for link in page.links}
            if crowded:
                self.assertEqual(rows["4.pdf"], "Jan 4, 2024 8:30 AM Agenda Minutes")
                self.assertEqual(rows["8.pdf"], "Jan 8, 2024 8:30 AM Agenda Minutes")
                self.assertIsNone(rows["x"])
            else:  # Few links can well be one row.
                self.assertTrue(rows["5.pdf"].startswith("From 1/1/2024"))

    def test_addresses_that_are_files_or_expire(self) -> None:
        api, cloud = "https://x.api.civicclerk.com/v1/Meetings", "https://x.blob.example/a.pdf"
        for url, kind, expires in (
            (f"{api}/GetMeetingFileStream(fileId=29,plainText=false)", "document", False),
            (f"{api}/GetMeetingFileStream(fileId=29,plainText=true)", "page_or_unknown", False),
            ("https://x.iqm2.com/Citizens/FileOpen.aspx?Type=14&ID=4", "document", False),
            ("https://x.iqm2.com/Citizens/Detail_Meeting.aspx?ID=4", "page_or_unknown", False),
            ("https://x.legistar.com/View.ashx?M=A&ID=1&GUID=2", "document", False),
            ("https://x.legistar.com/View.ashx?M=IC&ID=1&GUID=2", "page_or_unknown", False),
            ("https://content.civicplus.com/api/assets/ks-x/35567b4d-17e1-4895-add7-946240349951?c=1",
             "document", False),
            (f"{cloud}?skoid=1&sig=a%2B", "document", True),
            (f"{cloud}?design=1", "document", False),
            (f"{cloud}?X-Amz-Expires=60&X-Amz-Signature=a", "document", True),
        ):
            with self.subTest(url):
                link = ParsedLink(url, "")
                self.assertEqual((link.kind, link.expires), (kind, expires))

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

    def test_files_of_city_website_systems(self) -> None:
        for path, kind in (
            ("AgendaCenter/ViewFile/Minutes/_10272026-654", "document"),
            ("AgendaCenter/ViewFile/Agenda/_12152026-813?packet=true", "document"),
            ("Archive.aspx?ADID=5703", "document"),
            ("DocumentCenter/View/3259/Activity-Report-PDF", "document"),
            ("minutes.docx", "document"),
            ("minutes.doc", "unsupported_file"),
            ("AgendaCenter/City-Council-2", "page_or_unknown"),
            ("Archive.aspx?AMID=72", "page_or_unknown"),
        ):
            with self.subTest(path):
                (link,) = parse_page(f"<a href='/{path}'>x</a>".encode(), BASE).links
                self.assertEqual(link.kind, kind)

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

    def test_wanted_records_may_mention_arrests_and_lists_of_people_stay_out(self) -> None:
        news, minutes = Category.NEWS, Category.MEETINGS
        for text, heading, category in (
            ("Press Release: Arrest in Homicide", None, news),
            ("2 Arrested in Lacey's Spring Shooting", None, news),
            ("Warrant leads to arrest on Oak Street", "News", news),
            ("Police respond to active shooter incident", None, news),
            ("Jail Committee Minutes", None, minutes),
            ("Most Recent Crime and Crash Report", None, Category.CALLS),
            ("October 5, 2026 Minutes", "Jail Board", minutes),
            ("Sheriff's Sale Listings", None, Category.NOTICES),
            ("2025 Use of Force Report", None, Category.ACCOUNTABILITY),
        ):
            with self.subTest(text):
                self.assertIsNone(out_of_scope(text, None, heading, category))
        for text, heading in (
            ("Arrest Log", "Press Releases"), ("Arrests for 08/04/2026", "Press Releases"),
            ("Jail Roster", "News"), ("Daily Bookings", "News"), ("Inmate Search", "Minutes"),
            ("Most Wanted", "Crime Alerts"), ("Inmates", "News"),
        ):
            for category in Category:  # Whatever the model claims it to be.
                with self.subTest(text, category=category):
                    self.assertEqual(
                        out_of_scope(text, None, heading, category), "excluded_record_type"
                    )
        self.assertTrue(looks_relevant("October 5 Minutes"))
        self.assertFalse(looks_relevant("October 5 Minutes", categories=[Category.CALLS]))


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
