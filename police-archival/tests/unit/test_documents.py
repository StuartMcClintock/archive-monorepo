from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path
from typing import Any
from unittest import mock

from police_archive.documents.dates import extract_spans, verify_span
from police_archive.documents.signature import FileFacts, SignatureRejected, identify
from police_archive.models import ExtractionStatus, FileFormat
from police_archive.processing import ocr
from police_archive.processing.extract import PREVIEW_ROWS, extract, neutralize_cell
from tests.support.documents import (
    make_docx,
    make_encrypted_pdf,
    make_pdf,
    make_scanned_pdf,
    make_xlsx,
)


class DateTests(unittest.TestCase):
    def test_reads_common_label_formats(self) -> None:
        cases = {
            "Daily Log January 5, 2023": ("2023-01-05", "2023-01-05"),
            "call-log-2023-01-05.pdf": ("2023-01-05", "2023-01-05"),
            "Log_20230105_final": ("2023-01-05", "2023-01-05"),
            "Calls 01/05/2023": ("2023-01-05", "2023-01-05"),
            "calls 1-5-23.pdf": ("2023-01-05", "2023-01-05"),
            "Sept. 2021 calls": ("2021-09-01", "2021-09-30"),
            "calls_2020-02.csv": ("2020-02-01", "2020-02-29"),
            "2019 Calls for Service": ("2019-01-01", "2019-12-31"),
            "January 1-7, 2023": ("2023-01-01", "2023-01-07"),
            "January 30 - February 5, 2023": ("2023-01-30", "2023-02-05"),
        }
        for text, (start, end) in cases.items():
            with self.subTest(text):
                spans = extract_spans(text)
                self.assertEqual([(str(s.start), str(s.end)) for s in spans], [(start, end)])

    def test_joined_ranges(self) -> None:
        for text, end in (
            ("Calls 2015-2019", date(2019, 12, 31)),
            ("01/01/2015 to 03/31/2015", date(2015, 3, 31)),
        ):
            self.assertIsNotNone(verify_span(date(2015, 1, 1), end, [text]))

    def test_does_not_invent_dates(self) -> None:
        for text in ("Latest log", "FY2021 calls", "Document 1234567890", "02/30/2023", "Room 2"):
            with self.subTest(text):
                self.assertEqual(extract_spans(text), [])
        self.assertIsNone(verify_span(date(2020, 1, 1), date(2020, 12, 31), ["2021 calls"]))


class SignatureTests(unittest.TestCase):
    def rejects(self, reason: str, head: bytes, name: str, content_type: str | None = None) -> None:
        with self.subTest(name=name, reason=reason):
            with self.assertRaises(SignatureRejected) as caught:
                identify(FileFacts(head, (name,), content_type))
            self.assertEqual(caught.exception.reason, reason)

    def test_accepts_supported_types(self) -> None:
        cases = [
            (make_pdf("x"), "view.aspx", "application/pdf", FileFormat.PDF),
            (make_pdf("x"), "a.pdf", "application/octet-stream", FileFormat.PDF),
            (make_docx(["x"]), "minutes.docx", "application/octet-stream", FileFormat.DOCX),
            (make_docx(["x"]), "minutes.docx", "application/msword", FileFormat.DOCX),
            (b"a,b\n1,2\n", "a.csv", "application/vnd.ms-excel", FileFormat.CSV),
            (b'{"a": 1}', "export", "application/json", FileFormat.JSON),
            (b"plain", "a.txt", "text/plain", FileFormat.TEXT),
            (b"<!DOCTYPE html><html>", "log", "text/html", FileFormat.HTML),
            (make_xlsx([[1]]), "a.xlsx", "application/octet-stream", FileFormat.XLSX),
        ]
        for head, name, content_type, expected in cases:
            with self.subTest(name):
                self.assertEqual(identify(FileFacts(head, (name,), content_type)), expected)

    def test_rejects_everything_else(self) -> None:
        self.rejects("executable", b"MZ\x90", "calls.pdf", "application/pdf")
        self.rejects("executable", b"\x7fELF", "calls", None)
        self.rejects("script", b"#!/bin/sh\n", "calls.txt", "text/plain")
        self.rejects("dangerous_extension", b"a,b", "calls.csv.exe")
        self.rejects("dangerous_extension", b"PK\x03\x04", "calls.xlsm")
        self.rejects("archive", b"PK\x03\x04", "calls.zip")
        self.rejects("archive", b"PK\x03\x04", "calls", "application/octet-stream")
        self.rejects("legacy_office_or_encrypted_container", b"\xd0\xcf\x11\xe0", "calls.xls")
        self.rejects("type_mismatch", b"<html><body>Sign in", "calls.pdf", "text/html")
        self.rejects("type_mismatch", make_pdf("x"), "calls.pdf", "text/html")
        self.rejects("type_mismatch", b"not json", "calls.json", "application/json")
        self.rejects("unknown_type", b"\x00\x01\x02\x03", "calls.bin")
        self.rejects("unknown_type", b"text with no declared type", "calls")
        self.rejects("empty_file", b"", "calls.pdf")

    def test_every_claimed_name_counts(self) -> None:
        with self.assertRaises(SignatureRejected):
            identify(FileFacts(make_pdf("x"), ("a.pdf", "payload.js"), "application/pdf"))


class ExtractionTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name) / "out"
        self.out.mkdir()
        self.source = Path(directory.name) / "input.bin"

    def run_extract(self, kind: FileFormat, data: bytes, preview: bool = False):  # type: ignore[no-untyped-def]
        self.source.write_bytes(data)
        return extract(kind, self.source, self.out, preview)

    def test_pdf(self) -> None:
        result = self.run_extract(FileFormat.PDF, make_pdf("SYN-1 ALARM"))
        self.assertEqual(result.status, ExtractionStatus.EXTRACTED)
        self.assertIn("SYN-1 ALARM", (self.out / "text.txt").read_text())
        blank = self.run_extract(FileFormat.PDF, make_pdf(""))
        self.assertEqual(blank.status, ExtractionStatus.UNSUPPORTED)
        self.assertEqual(blank.detail, "pages:1;no_text_layer")

    def test_a_preview_recognizes_scans_and_reads_only_the_start(self) -> None:
        def preview(data: bytes, seen: dict[int, tuple[str, int]]) -> tuple[str, str]:
            with (mock.patch.object(ocr, "available", return_value=True),
                  mock.patch.object(ocr, "read_pages", return_value=seen) as reader):
                result = self.run_extract(FileFormat.PDF, data, preview=True)
            self.asked = reader.call_args.args[1] if reader.called else None
            return result.status.value, result.detail or ""

        self.assertEqual(preview(make_pdf("SYN " * 20), {}), ("extracted", "pages:1"))
        self.assertIsNone(self.asked)  # It has text of its own.
        good = {0: ("08:01 NOISE", 91), 1: ("08:02 ALARM", 74), 2: ("~;|", 12)}
        self.assertEqual(preview(make_scanned_pdf(5), good),
                         ("extracted", "pages:5;ocr_confidence:74"))
        self.assertEqual(self.asked, [0, 1, 2])
        text = (self.out / "text.txt").read_text()
        self.assertIn("08:02 ALARM", text)
        self.assertNotIn("~;|", text)
        for nothing in ({}, {0: ("~;|", 12)}):
            self.assertEqual(preview(make_scanned_pdf(), nothing),
                             ("unsupported", "pages:1;no_readable_text"))
        self.assertEqual(preview(make_encrypted_pdf(), {}), ("rejected", "encrypted_pdf"))
        rows = make_xlsx([[number] for number in range(PREVIEW_ROWS + 50)])
        self.run_extract(FileFormat.XLSX, rows, preview=True)
        self.assertEqual(len((self.out / "sheet-01.csv").read_text().split()), PREVIEW_ROWS)

    def test_scanned_pages_are_read_in_full_files(self) -> None:
        def read(data: bytes, seen: Any, **options: Any) -> tuple[str, str]:
            with (mock.patch.object(ocr, "available", return_value=True),
                  mock.patch.object(ocr, "read_pages", side_effect=seen) as reader):
                self.source.write_bytes(data)
                result = extract(FileFormat.PDF, self.source, self.out, **options)
            self.asked = reader.call_args.args if reader.called else None
            return result.status.value, result.detail or ""

        some = [{n: (f"PAGE {n} motion carried", 90) for n in range(4)}]
        self.assertEqual(read(make_scanned_pdf(5), some),
                         ("extracted", "pages:5;ocr_confidence:90;scanned_pages_not_read:1"))
        self.assertEqual(self.asked[1], [0, 1, 2, 3, 4])
        self.assertLessEqual(self.asked[2], 120)
        text = (self.out / "text.txt").read_text()
        self.assertIn("--- page 4 of 5 ---\nPAGE 3 motion carried", text)
        self.assertEqual(read(make_scanned_pdf(), RuntimeError()),
                         ("unsupported", "pages:1;ocr_failed:RuntimeError;no_text_layer"))
        self.assertEqual(read(make_pdf("short"), RuntimeError()),
                         ("extracted", "pages:1;ocr_failed:RuntimeError"))
        self.assertEqual(read(make_scanned_pdf(), some, recognize=False),
                         ("unsupported", "pages:1;no_text_layer"))
        self.assertIsNone(self.asked)

    def test_one_bad_page_does_not_cost_the_others(self) -> None:
        good = "A page with quite enough text of its own to be read"
        broken = mock.Mock(extract_text=mock.Mock(side_effect=ValueError("too many tokens")))
        fine = mock.Mock(extract_text=mock.Mock(return_value=good))
        for pages, expected in (
            ([fine, broken, fine], ("extracted", "pages:3;pages_with_errors:1")),
            ([broken], ("failed", "parse_error:ValueError")),
        ):
            with mock.patch("pypdf.PdfReader", return_value=mock.Mock(
                    is_encrypted=False, pages=pages)):
                result = self.run_extract(FileFormat.PDF, make_pdf("x"))
            self.assertEqual((result.status.value, result.detail), expected)
        self.assertEqual((self.out / "text.txt").read_text().count(good), 2)

    def test_docx(self) -> None:
        result = self.run_extract(FileFormat.DOCX, make_docx(
            ["Town Council Minutes", "October 27, 2026"], [["Motion", "Vote"], ["Pave", "5-0"]]
        ))
        self.assertEqual((result.status, result.outputs),
                         (ExtractionStatus.EXTRACTED, ["text.txt"]))
        self.assertEqual((self.out / "text.txt").read_text(),
                         "Town Council Minutes\nOctober 27, 2026\nMotion\tVote\nPave\t5-0\n")
        for detail, data in {
            "macro_enabled": make_docx(["x"], extra={"word/vbaProject.bin": b"x"}),
            "embedded_objects": make_docx(["x"], extra={"word/embeddings/a.bin": b"x"}),
            "xml_with_a_document_type": make_docx(["x"], prefix="<!DOCTYPE a [<!ENTITY b 'c'>]>"),
            "not_a_docx": make_xlsx([["x"]]),
        }.items():
            with self.subTest(detail):
                refused = self.run_extract(FileFormat.DOCX, data)
                self.assertEqual((refused.status, refused.detail),
                                 (ExtractionStatus.REJECTED, detail))
        self.assertEqual(self.run_extract(FileFormat.DOCX, make_docx([""])).detail, "no_text")

    @unittest.skipUnless(ocr.available(), "needs the language data of the processor image")
    def test_real_text_recognition(self) -> None:
        self.source.write_bytes(make_pdf("0815 NOISE COMPLAINT River Park"))  # Drawn, then read.
        text, confidence = ocr.read_pages(self.source, [0])[0]
        self.assertIn("NOISE COMPLAINT", text)
        self.assertGreater(confidence, 60)

    def test_encrypted_and_malformed_pdf(self) -> None:
        result = self.run_extract(FileFormat.PDF, make_encrypted_pdf())
        self.assertEqual(result.status, ExtractionStatus.REJECTED)
        self.assertEqual(result.detail, "encrypted_pdf")
        broken = self.run_extract(FileFormat.PDF, b"%PDF-1.4 garbage")
        self.assertEqual(broken.status, ExtractionStatus.FAILED)

    def test_html_keeps_table_rows_and_drops_scripts(self) -> None:
        page = b"<html><script>evil()</script><table><tr><td>08:01</td><td>ALARM</td></tr></table>"
        self.run_extract(FileFormat.HTML, page)
        text = (self.out / "text.txt").read_text()
        self.assertIn("08:01\tALARM", text)
        self.assertNotIn("evil", text)

    def test_xlsx_neutralizes_formula_like_text(self) -> None:
        data = make_xlsx([["@SUM(A1)", "+1", -3, "plain"]])
        result = self.run_extract(FileFormat.XLSX, data)
        text = (self.out / result.outputs[0]).read_text().strip()
        self.assertEqual(text, "'@SUM(A1),'+1,-3,plain")
        self.assertEqual(neutralize_cell("  =cmd"), "'  =cmd")

    def test_xlsx_structural_rejections(self) -> None:
        cases = {
            "macro_enabled": {"xl/vbaProject.bin": b"x"},
            "embedded_objects": {"xl/embeddings/oleObject1.bin": b"x"},
            "unsafe_zip_entry_name": {"../../escape.txt": b"x"},
        }
        for reason, entries in cases.items():
            with self.subTest(reason):
                result = self.run_extract(FileFormat.XLSX, make_xlsx([[1]], entries))
                self.assertEqual(result.status, ExtractionStatus.REJECTED)
                self.assertEqual(result.detail, reason)
        broken = self.run_extract(FileFormat.XLSX, b"PK\x03\x04 broken")
        self.assertEqual(broken.detail, "invalid_xlsx_container")

    def test_xlsx_compression_bomb(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("xl/workbook.xml", b"0" * 30_000_000)
        result = self.run_extract(FileFormat.XLSX, buffer.getvalue())
        self.assertEqual(result.detail, "suspicious_compression")

    def test_native_formats(self) -> None:
        result = self.run_extract(FileFormat.CSV, "a,b\n1,é\n".encode("cp1252"))
        self.assertEqual(result.detail, "rows:2;columns:2;encoding:cp1252")
        self.assertEqual(result.outputs, [])
        self.assertEqual(
            self.run_extract(FileFormat.JSON, b"[1, 2]").status, ExtractionStatus.NATIVE
        )
        self.assertEqual(self.run_extract(FileFormat.JSON, b"[1,").status, ExtractionStatus.FAILED)
        nested = self.run_extract(FileFormat.JSON, b"[" * 200_000)
        self.assertIn(nested.status, (ExtractionStatus.REJECTED, ExtractionStatus.FAILED))


if __name__ == "__main__":
    unittest.main()
