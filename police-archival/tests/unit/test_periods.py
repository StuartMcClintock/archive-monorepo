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
    show,
    work_out,
)
from police_archive.models import DateSpan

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
