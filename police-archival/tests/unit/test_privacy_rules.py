"""The patterns of the call-log review. All names, numbers and addresses are made up."""

from __future__ import annotations

import unittest

from police_archive.privacy.rules import signs


class SignTests(unittest.TestCase):
    def test_a_birth_date(self) -> None:
        for text in ("DOB: 01/02/1980", "D.O.B. 1-2-80", "Date of Birth:\n 1980-01-02",
                     "birthdate 01/02/1980"):
            self.assertEqual(signs(text), {"birth_date"}, text)
        for text in ("01/02/2026 14:05 TRAFFIC STOP", "DOB: unknown", "32 YOF", "DOB requested"):
            self.assertEqual(signs(text), set(), text)

    def test_a_birth_date_in_a_table(self) -> None:
        table = "call,date_of_birth\n1,1980-01-02\n"
        self.assertEqual(signs(table, table=True), {"birth_date"})
        self.assertEqual(signs(table), set())
        self.assertEqual(signs("call,date_of_birth\n1,\n", table=True), set())

    def test_a_social_security_number(self) -> None:
        self.assertEqual(signs("SSN: 123-45-6789"), {"social_security_number"})
        self.assertEqual(signs("Case 123-45-6789"), set())

    def test_phones_count_when_there_are_many(self) -> None:
        own = "Aville Police (555) 010-1000, records 555-010-1001, tips 555.010.1002\n"
        self.assertEqual(signs(own * 30), set())
        self.assertEqual(signs(own + "caller at 555-010-2000"), {"phone"})
        self.assertEqual(signs("2026-001-0001 2026-001-0002 2026-001-0003 2026-001-0004"), set())

    def test_names(self) -> None:
        for text in ("Caller: Doe, Jane", "Victim Name: Jane Doe", "REPORTING PARTY: JANE DOE"):
            self.assertEqual(signs(text), {"name"}, text)
        for text in ("Caller: refused to say", "Victim: Female, 30", "Suspect: Unknown Male"):
            self.assertEqual(signs(text), set(), text)
        people = ("DOE, JANE", "ROE, RICHARD A", "POE, ANNA", "MOE, MAX", "LOE, LENA")
        self.assertEqual(signs("\n".join(people)), {"name"})
        self.assertEqual(signs("\n".join(people[:1] * 9)), set())
        self.assertEqual(signs("\n".join(f"{day}, January 5" for day in (
            "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"))), set())

    def test_addresses_with_a_house_number(self) -> None:
        exact = "1217 W OAK ST\n34 Elm Avenue Apt 2\n8 N 12TH ST\n"
        self.assertEqual(signs(exact), {"address"})
        self.assertEqual(signs("City Hall, 101 Main St\n" * 9), set())
        for text in ("1200 W OAK ST\n300 Elm Ave\n4100 N 12TH ST",
                     "1217 BLOCK OAK ST\n34 blk of Elm Ave\n8 Block Main St",
                     "12XX OAK ST\n3XX ELM AVE\n41XX MAIN ST",
                     "OAK ST / 5TH AVE\nI-70 HWY\nMAIN ST & ELM ST",
                     "14:05 OAK ST\n01/02/2026 ELM AVE\n14:07 MAIN ST"):
            self.assertEqual(signs(text), set(), text)


if __name__ == "__main__":
    unittest.main()
