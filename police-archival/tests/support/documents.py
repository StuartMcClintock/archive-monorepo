"""Builds tiny synthetic PDF, XLSX and DOCX files in memory."""

from __future__ import annotations

import io
import zipfile
import zlib

from openpyxl import Workbook


def make_pdf(text: str, trailer_extra: str = "") -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Filter /Standard /V 1 /R 2 /O (" + b"o" * 32 + b") /U (" + b"u" * 32 + b") /P -4 >>",
    ]
    return _pdf_file(objects, trailer_extra)


def _pdf_file(objects: list[bytes], trailer_extra: str = "") -> bytes:
    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(output)
    output += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        output += b"%010d 00000 n \n" % offset
    output += b"trailer\n<< /Size %d /Root 1 0 R %s >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, trailer_extra.encode(), xref,
    )
    return bytes(output)


def make_scanned_pdf(pages: int = 1) -> bytes:
    """Pages that only hold a picture. The picture is blank: what it says is up to the test."""
    picture = zlib.compress(b"\xff" * 80 * 100)
    kids = b" ".join(b"%d 0 R" % (5 + number) for number in range(pages))
    drawing = b"q 612 0 0 792 0 0 cm /I Do Q"
    page = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 3 0 R "
            b"/Resources << /XObject << /I 4 0 R >> >> >>")
    return _pdf_file([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, pages),
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(drawing), drawing),
        b"<< /Type /XObject /Subtype /Image /Width 80 /Height 100 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n%s\nendstream"
        % (len(picture), picture),
        *[page] * pages,
    ])


def make_encrypted_pdf() -> bytes:
    return make_pdf("secret", "/Encrypt 6 0 R /ID [(aaaaaaaaaaaaaaaa) (aaaaaaaaaaaaaaaa)]")


def make_xlsx(rows: list[list[object]], extra_entries: dict[str, bytes] | None = None) -> bytes:
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    if extra_entries:
        with zipfile.ZipFile(buffer, "a") as archive:
            for name, data in extra_entries.items():
                archive.writestr(name, data)
    return buffer.getvalue()


def make_docx(
    paragraphs: list[str],
    rows: list[list[str]] | None = None,
    extra: dict[str, bytes] | None = None,
    prefix: str = "",
) -> bytes:
    def paragraph(text: str) -> str:
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    table = "".join(
        "<w:tr>" + "".join(f"<w:tc>{paragraph(cell)}</w:tc>" for cell in row) + "</w:tr>"
        for row in rows or []
    )
    body = "".join(map(paragraph, paragraphs)) + (f"<w:tbl>{table}</w:tbl>" if table else "")
    space = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    parts = {
        "[Content_Types].xml": b"<Types/>",
        "word/document.xml": f"<?xml version='1.0' encoding='UTF-8'?>{prefix}<w:document "
        f"xmlns:w='{space}'><w:body>{body}</w:body></w:document>".encode(),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in (parts | (extra or {})).items():
            archive.writestr(name, data)
    return buffer.getvalue()
