"""Conversions run only inside the offline processor.

No macros, no formula evaluation, no external references, no archive extraction to disk. Pages are
drawn only to recognize the text of a scan. Outputs go to fixed names chosen here, never
to names taken from the document.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from police_archive.models import ExtractionStatus, FileFormat
from police_archive.processing import ocr

MAX_TEXT_CHARS = 50_000_000
MAX_PDF_PAGES = 5_000
MAX_ZIP_ENTRIES = 5_000
MAX_UNZIPPED_BYTES = 1_000_000_000
MAX_ZIP_RATIO = 200
MAX_SHEETS = 50
MAX_CELLS = 20_000_000
SOFT_DEADLINE_SECONDS = 150
# Since the start of the file. The worker is stopped after 180 seconds of computing, and one page
# can take 30.
OCR_DEADLINE_SECONDS = 120
MAX_DOCX_XML_BYTES = 50_000_000
_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
PREVIEW_PAGES, PREVIEW_ROWS = 3, 200
MIN_PAGE_CHARS = 40  # With less, a page is probably a scan with a stamp or a page number.
MIN_CONFIDENCE = 50  # Below this, recognized text is mostly noise.
_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r", "\n")


class Rejected(Exception):
    """Structurally unsafe or out of policy: the original belongs in quarantine."""


class Unsupported(Exception):
    """Safe to keep, but no text could be derived."""


@dataclass
class Extraction:
    status: ExtractionStatus
    detail: str | None = None
    outputs: list[str] = field(default_factory=list)


def neutralize_cell(value: Any) -> Any:
    """Prefix text that a spreadsheet application would run as a formula."""
    if isinstance(value, str) and value.lstrip(" ").startswith(_FORMULA_TRIGGERS):
        return "'" + value
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def extract(
    file_format: FileFormat,
    source: Path,
    output_dir: Path,
    preview: bool = False,
    recognize: bool = True,
) -> Extraction:
    """A preview reads only the start of a PDF or workbook."""
    handlers: dict[FileFormat, Callable[[Path, Path], Extraction]] = {
        FileFormat.PDF: _pdf_preview if preview else partial(_pdf, recognize=recognize),
        FileFormat.HTML: _html,
        FileFormat.XLSX: partial(_xlsx, max_rows=PREVIEW_ROWS) if preview else _xlsx,
        FileFormat.DOCX: _docx,
        FileFormat.CSV: _csv,
        FileFormat.JSON: _json,
        FileFormat.TEXT: _text,
    }
    try:
        return handlers[file_format](source, output_dir)
    except Rejected as exc:
        return Extraction(ExtractionStatus.REJECTED, str(exc))
    except Unsupported as exc:
        return Extraction(ExtractionStatus.UNSUPPORTED, str(exc))
    except (MemoryError, RecursionError) as exc:
        return Extraction(ExtractionStatus.REJECTED, f"resource_exhaustion:{type(exc).__name__}")
    except Exception as exc:  # Parsers raise many types on malformed input.
        return Extraction(ExtractionStatus.FAILED, f"parse_error:{type(exc).__name__}")


def _write_text(output_dir: Path, name: str, text: str) -> str:
    (output_dir / name).write_text(text, encoding="utf-8", errors="replace", newline="\n")
    return name


def _pdf(source: Path, output_dir: Path, recognize: bool = True) -> Extraction:
    from pypdf import PdfReader

    started = time.monotonic()
    with source.open("rb") as handle:
        reader = PdfReader(handle, strict=False)
        if reader.is_encrypted:
            raise Rejected("encrypted_pdf")
        page_count = len(reader.pages)
        if page_count > MAX_PDF_PAGES:
            raise Unsupported(f"too_many_pages:{page_count}")
        texts: list[str] = []
        failed: Exception | None = None
        failures = characters = 0
        for number, page in enumerate(reader.pages, start=1):
            try:
                text = page.extract_text() or ""
            except MemoryError:
                raise
            except Exception as exc:  # One complicated drawing must not cost all other pages.
                text, failed, failures = "", exc, failures + 1
            characters += len(text)
            if characters > MAX_TEXT_CHARS:
                raise Unsupported("extracted_text_too_large")
            if time.monotonic() - started > SOFT_DEADLINE_SECONDS:
                raise Unsupported(f"time_limit_at_page:{number}")
            texts.append(text)
    if failed and failures == page_count:
        raise failed
    detail = f"pages:{page_count}" + (f";pages_with_errors:{failures}" if failures else "")
    if recognize:
        left = OCR_DEADLINE_SECONDS - (time.monotonic() - started)
        detail += _recognize(source, texts, max(left, 0))
    if not any(text.strip() for text in texts):
        raise Unsupported(f"{detail};no_text_layer")
    name = _write_text(output_dir, "text.txt", "".join(
        f"--- page {number} of {page_count} ---\n{text}\n"
        for number, text in enumerate(texts, start=1)
    ))
    return Extraction(ExtractionStatus.EXTRACTED, detail, [name])


def _scanned(texts: list[str]) -> list[int]:
    return [n for n, text in enumerate(texts) if len("".join(text.split())) < MIN_PAGE_CHARS]


def _recognize(source: Path, texts: list[str], seconds: float | None = None) -> str:
    """Fill in the text of scanned pages. Returns what to add to the detail."""
    scanned = _scanned(texts)
    if not scanned or not ocr.available():
        return ""
    try:
        seen = ocr.read_pages(source, scanned, seconds)
    except Exception as exc:  # The text that the file has of its own is still good.
        return f";ocr_failed:{type(exc).__name__}"
    good = {n: found for n, found in seen.items() if found[1] >= MIN_CONFIDENCE}
    for number, (text, _) in good.items():
        if len(text.split()) > len(texts[number].split()):
            texts[number] = text
    added = f";ocr_confidence:{min(sure for _, sure in good.values())}" if good else ""
    if seconds is not None and len(seen) < len(scanned):
        added += f";scanned_pages_not_read:{len(scanned) - len(seen)}"
    return added


def _pdf_preview(source: Path, output_dir: Path) -> Extraction:
    from pypdf import PdfReader

    with source.open("rb") as handle:
        reader = PdfReader(handle, strict=False)
        if reader.is_encrypted:
            raise Rejected("encrypted_pdf")
        page_count = len(reader.pages)
        first = range(min(page_count, PREVIEW_PAGES))
        texts = [reader.pages[number].extract_text() or "" for number in first]
    detail = f"pages:{page_count}" + _recognize(source, texts)
    if not any(text.strip() for text in texts):
        raise Unsupported(f"{detail};no_readable_text")
    name = _write_text(output_dir, "text.txt", "\n".join(texts))
    return Extraction(ExtractionStatus.EXTRACTED, detail, [name])


def _html(source: Path, output_dir: Path) -> Extraction:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(source.read_bytes(), "html.parser")
    for node in soup(["script", "style", "noscript", "template", "svg", "iframe", "object"]):
        node.decompose()
    for row in soup.find_all("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"])]
        if cells and not row.find("table"):
            row.replace_with("\n" + "\t".join(cells) + "\n")
    text = re.sub(r"\n[ \t]*(?:\n[ \t]*)+", "\n\n", soup.get_text("\n")).strip()
    if not text:
        raise Unsupported("no_static_text")
    if len(text) > MAX_TEXT_CHARS:
        raise Unsupported("extracted_text_too_large")
    return Extraction(
        ExtractionStatus.EXTRACTED, None, [_write_text(output_dir, "text.txt", text + "\n")]
    )


def inspect_office_container(source: Path, kind: str, main_part: str) -> list[str]:
    """Check the zip directory before any XML is parsed. Returns non-fatal notes."""
    try:
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
    except zipfile.BadZipFile as exc:
        raise Rejected(f"invalid_{kind}_container") from exc
    if len(entries) > MAX_ZIP_ENTRIES:
        raise Rejected("too_many_zip_entries")
    unzipped = sum(entry.file_size for entry in entries)
    compressed = sum(entry.compress_size for entry in entries) or 1
    if unzipped > MAX_UNZIPPED_BYTES or (
        unzipped > 10_000_000 and unzipped / compressed > MAX_ZIP_RATIO
    ):
        raise Rejected("suspicious_compression")
    names = {entry.filename.lower() for entry in entries}
    if any(entry.flag_bits & 0x1 for entry in entries):
        raise Rejected(f"encrypted_{kind}")
    if any("vbaproject" in name or "/macrosheets/" in name for name in names):
        raise Rejected("macro_enabled")
    if any("/embeddings/" in name or "/activex/" in name for name in names):
        raise Rejected("embedded_objects")
    if any(".." in name or name.startswith(("/", "\\")) for name in names):
        raise Rejected("unsafe_zip_entry_name")
    if main_part not in names:
        raise Rejected(f"not_a_{kind}")
    return ["external_links_ignored"] if any("/externallinks/" in name for name in names) else []


def _docx(source: Path, output_dir: Path) -> Extraction:
    """The text of the body, with table rows on one line. Nothing else in the file is read."""
    inspect_office_container(source, "docx", "word/document.xml")
    with zipfile.ZipFile(source) as archive:
        with archive.open("word/document.xml") as handle:
            data = handle.read(MAX_DOCX_XML_BYTES + 1)
    if len(data) > MAX_DOCX_XML_BYTES:
        raise Unsupported("document_too_large")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise Unsupported("not_utf8") from exc
    if "<!doctype" in text.lower() or "<!entity" in text.lower():
        raise Rejected("xml_with_a_document_type")
    body = ElementTree.fromstring(text).find(f"{_WORD}body")
    lines = _word_lines(body) if body is not None else []
    if not any(line.strip() for line in lines):
        raise Unsupported("no_text")
    name = _write_text(output_dir, "text.txt", "\n".join(lines) + "\n")
    return Extraction(ExtractionStatus.EXTRACTED, None, [name])


def _word_lines(node: ElementTree.Element) -> list[str]:
    lines: list[str] = []
    for child in node:
        if child.tag == f"{_WORD}p":
            lines += _word_paragraph(child).split("\n")
        elif child.tag == f"{_WORD}tr":
            cells = (" ".join(_word_lines(cell)).strip() for cell in child.iter(f"{_WORD}tc"))
            lines.append("\t".join(cells))
        else:  # Tables, content controls and the like hold paragraphs or rows of their own.
            lines += _word_lines(child)
    return lines


def _word_paragraph(paragraph: ElementTree.Element) -> str:
    parts = []
    for node in paragraph.iter():
        if node.tag == f"{_WORD}t":
            parts.append(node.text or "")
        elif node.tag == f"{_WORD}tab":
            parts.append("\t")
        elif node.tag in (f"{_WORD}br", f"{_WORD}cr"):
            parts.append("\n")
    return "".join(parts)


def _xlsx(source: Path, output_dir: Path, max_rows: int | None = None) -> Extraction:
    notes = inspect_office_container(source, "xlsx", "xl/workbook.xml")
    from openpyxl import load_workbook

    # data_only reads cached results; formulas are never evaluated. keep_links=False drops
    # external workbook references. A handle is passed because openpyxl judges paths by their
    # extension, and quarantined files deliberately have none that means anything.
    outputs: list[str] = []
    cells = 0
    handle = source.open("rb")
    workbook = None
    try:
        workbook = load_workbook(handle, read_only=True, data_only=True, keep_links=False)
        if len(workbook.worksheets) > MAX_SHEETS:
            raise Unsupported("too_many_sheets")
        for index, sheet in enumerate(workbook.worksheets, start=1):
            name = f"sheet-{index:02d}.csv"
            with (output_dir / name).open("w", encoding="utf-8", newline="") as output:
                writer = csv.writer(output)
                for row in sheet.iter_rows(values_only=True, max_row=max_rows):
                    cells += len(row)
                    if cells > MAX_CELLS:
                        raise Unsupported("too_many_cells")
                    writer.writerow([neutralize_cell(value) for value in row])
            outputs.append(name)
    finally:
        if workbook is not None:
            workbook.close()
        handle.close()
    if not outputs:
        raise Unsupported("no_worksheets")
    detail = ";".join([f"sheets:{len(outputs)}", "formula_like_text_prefixed", *notes])
    return Extraction(ExtractionStatus.EXTRACTED, detail, outputs)


def _decode(source: Path) -> tuple[str, str]:
    data = source.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    try:
        return data.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace"), "cp1252"


def _csv(source: Path, output_dir: Path) -> Extraction:
    text, encoding = _decode(source)
    rows = 0
    columns = 0
    for row in csv.reader(io.StringIO(text, newline="")):
        rows += 1
        columns = max(columns, len(row))
    return Extraction(
        ExtractionStatus.NATIVE, f"rows:{rows};columns:{columns};encoding:{encoding}"
    )


def _json(source: Path, output_dir: Path) -> Extraction:
    text, encoding = _decode(source)
    value = json.loads(text)
    size = f"items:{len(value)}" if isinstance(value, list) else "object"
    return Extraction(ExtractionStatus.NATIVE, f"{size};encoding:{encoding}")


def _text(source: Path, output_dir: Path) -> Extraction:
    _, encoding = _decode(source)
    return Extraction(ExtractionStatus.NATIVE, f"encoding:{encoding}")
