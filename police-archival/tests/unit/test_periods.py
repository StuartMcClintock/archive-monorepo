"""Periods are worked out from labels, the path and the document, by fixed rules."""

from __future__ import annotations

import unittest
from datetime import date

from police_archive.documents.dates import extract_spans, extract_yearless
from police_archive.documents.period import (
    DocumentDates,
    Labels,
    Period,
    read_document,
    read_period,
    show,
    work_out,
)
from police_archive.models import Classification, DateSpan

TODAY = date(2026, 12, 24)
PATH = ("Quarter 1: Jan. - March", "2026", "Call for Service Logs | City")


def log(first: int, last: int, *, month: int = 1, year: int = 2026, calls: int = 20) -> str:
    return "\n".join(
        f"26-{day:02}{n:03}  {month:02}/{day:02}/{year} {n % 24:02}:15  TRAFFIC STOP  MAIN ST"
        for day in range(first, last + 1)
        for n in range(calls)
    )


def decide(
    link: str, path: tuple[str, ...], text: str, suggestion: DateSpan | None = None
) -> Period:
    return work_out(Labels((link,), path), read_document(text, TODAY), TODAY, None, suggestion)


class PeriodTests(unittest.TestCase):
    def test_wording_of_periods(self) -> None:
        for text, expected in {
            "Quarter 1: Jan. - March 2026": "2026-01-01 to 2026-03-31",
            "2026 Quarter 1": "2026-01-01 to 2026-03-31",
            "Q3 2025": "2025-07-01 to 2025-09-30",
            "Third Quarter of 2024": "2024-07-01 to 2024-09-30",
            "Dec 28 - Jan 3, 2026": "2025-12-28 to 2026-01-03",
            "Dec. - Feb. 2026": "2025-12-01 to 2026-02-28",
        }.items():
            with self.subTest(text):
                self.assertEqual([show(span) for span in extract_spans(text)], [expected])
        for text in ("FY2021 Q1", "Records that may help", "-folder-707", "639033748527270000"):
            with self.subTest(text):
                self.assertEqual((extract_spans(text), extract_yearless(text)), ([], []))

    def test_clues_are_weighed(self) -> None:
        week, stated = log(5, 11), "From: 01/05/2026 00:00:00 To: 01/11/2026 23:59:59\n"
        printed = "Printed 1/12/2026 8:00\n" + week + "\n1/12/2026"
        new_year = log(29, 31, month=12, year=2025) + "\n" + log(1, 4)
        rows = "\n".join(f"01/{d:02}/2026 10:00 - 01/{d:02}/2026 10:30 STOP" for d in range(5, 12))
        pages = "".join(
            f"--- page {n} of 3 ---\nCity PD 1/12/2026 8:03 Page {n} of 3\n{log(4 + n, 5 + n)}\n"
            for n in (1, 2, 3)
        )
        january, one_week = "2026-01-01 to 2026-01-31", "2026-01-05 to 2026-01-11"
        for name, link, path, text, certainty, span in (
            ("path has the year, calls agree", "Jan. 5 - 11", PATH, week, "confirmed", one_week),
            ("print dates do not count", "Jan. 5 - 11", PATH, printed, "confirmed", one_week),
            ("stated in the document", "Download", PATH, stated + week, "confirmed", one_week),
            ("the document has the year", "Jan. 5 - 11", PATH[:1], week, "likely", one_week),
            ("only the calls", "Download", PATH, week, "likely", one_week),
            ("rows are not periods", "Download", (), rows, "likely", one_week),
            ("print date on every page", "Download", (), pages, "likely",
             "2026-01-05 to 2026-01-08"),
            ("no year anywhere", "Nov. 5 - 11", (), "", "uncertain", "2026-11-05 to 2026-11-11"),
            ("no year, and not yet this year", "Dec. 27 - 31", (), "", "uncertain",
             "2025-12-27 to 2025-12-31"),
            ("around New Year", "Dec. 29 - Jan. 4", PATH, new_year, "likely",
             "2025-12-29 to 2026-01-04"),
            ("a scan with a dated link", "Jan. 5 - 11", PATH, "", "likely", one_week),
            ("few calls do not shorten a month", "January 2026", (), log(5, 5, calls=2), "likely",
             january),
            ("a scan in a folder", "Download", PATH, "", "uncertain", "2026-01-01 to 2026-03-31"),
            ("link and document disagree", "Feb. 2 - 8", PATH, week, "uncertain", one_week),
            ("folder and document disagree", "Download", ("Quarter 3", "2025"), week, "uncertain",
             one_week),
            ("a single date", "Log", (), "x\n1/12/2026", "uncertain", "2026-01-12"),
            ("a year that is not over", "2026 calls", (),
             "\n".join(log(1, 28, month=m, calls=2) for m in range(1, 13)), "likely",
             "2026-01-01 to 2026-12-24"),
            ("nothing", "Download", (), "hello", "unknown", None),
        ):
            with self.subTest(name):
                period = decide(link, path, text)
                shown = show(period.span) if period.span else None
                self.assertEqual((period.certainty.value, shown), (certainty, span), period.clues)
                self.assertEqual(period.coverage is None, certainty in ("uncertain", "unknown"))

    def test_documents_about_one_day_or_issue(self) -> None:
        minutes = (
            "TOWN COUNCIL\nREGULAR MEETING MINUTES\nOctober 27, 2026\nCall to order\n"
            + "\n" * 30 + "x\n" * 30
            + "Minutes of October 13, 2026 approved. Grant due 12/01/2025. Fair on June 5, 2026.\n"
        )
        day, month = "2026-10-27", "2026-10-01 to 2026-10-31"
        for name, link, path, text, certainty, span in (
            ("link and heading agree", ("October 27, 2026",), (), minutes, "confirmed", day),
            ("dates it mentions do not count", ("10/27/2026",), (), minutes, "confirmed", day),
            ("a scan", ("October 27, 2026",), (), "", "likely", day),
            ("the link leads to another file", ("Sept 8, 2026",), (), minutes, "uncertain",
             "2026-09-08"),
            ("only the document", ("Minutes",), (), minutes, "likely", day),
            ("filed below a year", ("Minutes", "2026"), (), minutes, "likely", day),
            ("in a folder of a year", ("Minutes",), ("2026 Minutes",), minutes, "likely", day),
            ("in the folder of another year", ("Minutes",), ("2024",), minutes, "uncertain", day),
            ("the filename says more", ("Minutes", "2026", "_10272026-6"), (), "", "likely", day),
            ("the year is in the document", ("October 27",), (), minutes, "confirmed", day),
            ("the year is in the heading", ("October 27", "2026"), (), "", "likely", day),
            ("minutes of a whole year", ("2025 Minutes", "2025-Minutes-2.6.26.pdf"), (),
             "January 8, 2025\nCall to order", "likely", "2025-01-01 to 2025-12-31"),
            ("a yearly report", ("2025 Use of Force Report",), (), "Chief's message, May 2026",
             "likely", "2025-01-01 to 2025-12-31"),
            ("a newsletter", ("October 2026",), (), "Town News\nOctober 2026", "confirmed", month),
            ("an agenda of a coming meeting", ("January 4, 2027 Agenda",), (),
             "AGENDA\nJanuary 4, 2027", "confirmed", "2027-01-04"),
            ("nothing", ("Download",), (), "hello", "unknown", None),
        ):
            with self.subTest(name):
                period = read_period(
                    Classification.MEETING_MINUTES, Labels(link, path), text, TODAY
                )
                shown = show(period.span) if period.span else None
                self.assertEqual((period.certainty.value, shown), (certainty, span), period.clues)
        claim = DateSpan(start=date(2020, 1, 1), end=date(2020, 1, 1))
        guess = read_period(
            Classification.MEETING_MINUTES, Labels(("Download",)), "", TODAY, None, claim
        )
        self.assertEqual((guess.certainty.value, guess.guess), ("uncertain", claim))

    def test_news_is_dated_below_its_title(self) -> None:
        """Web pages begin with menus, and end with teasers of other news."""
        title = "Man charged with OUI more than three times legal limit"
        menu = f"Blog - {title}\nSkip to Main Content\n" + "Menu\n" * 30
        page = menu + title + "\nPosted on December 16, 2026 at 10:38 AM\nOn December 14, police"
        other = "\nRelated\nCouncil Meeting Times Changing\nPosted on December 18, 2026\n"
        for name, link, text, certainty, span in (
            ("the day it was posted", title, page + other, "likely", "2026-12-16"),
            ("only the news below it", title, menu + title + "\nText" * 9 + other, "unknown", None),
            ("a shortened label", title[:44] + "...", page, "likely", "2026-12-16"),
            ("an event to come", "2027 Closures", menu + "January 1, 2027", "unknown", None),
        ):
            with self.subTest(name):
                period = read_period(Classification.NEWS_RELEASE, Labels((link,)), text, TODAY)
                shown = show(period.span) if period.span else None
                self.assertEqual((period.certainty.value, shown), (certainty, span), period.clues)

    def test_the_agent_alone_proves_nothing(self) -> None:
        claim = DateSpan(start=date(2010, 1, 1), end=date(2021, 12, 31))
        guess = decide("Download", (), "", claim)
        self.assertEqual(guess.certainty.value, "uncertain")
        self.assertEqual((guess.coverage, guess.guess), (None, claim))
        self.assertEqual(show(decide("Jan. 5 - 11", PATH, log(5, 11), claim).span or claim),
                         "2026-01-05 to 2026-01-11")

    def test_future_dates_are_not_coverage(self) -> None:
        self.assertIsNone(decide("2031 calls", (), "").span)
        self.assertEqual(read_document(log(1, 9, year=2031), TODAY), DocumentDates())


if __name__ == "__main__":
    unittest.main()
