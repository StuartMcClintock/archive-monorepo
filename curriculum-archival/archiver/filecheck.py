"""Identify files by their contents, never by their name, and refuse ones that are unsafe or unsupported."""
import re
import zipfile
from dataclasses import dataclass, field

TYPES = {  # type: (extension, media type)
    "pdf": (".pdf", "application/pdf"),
    "docx": (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "xlsx": (".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "pptx": (".pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "doc": (".doc", "application/msword"),
    "xls": (".xls", "application/vnd.ms-excel"),
    "ppt": (".ppt", "application/vnd.ms-powerpoint"),
    "odt": (".odt", "application/vnd.oasis.opendocument.text"),
    "rtf": (".rtf", "application/rtf"),
    "html": (".html", "text/html"),
    "csv": (".csv", "text/csv"),
    "txt": (".txt", "text/plain"),
    "png": (".png", "image/png"),
    "jpg": (".jpg", "image/jpeg"),
    "tiff": (".tiff", "image/tiff"),
}
HTML_START = re.compile(rb"<(!doctype\s+html|html|head|body)[\s>]", re.I)


class RejectedFile(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


@dataclass
class FileInfo:
    type: str
    warnings: list = field(default_factory=list)

    @property
    def extension(self):
        return TYPES[self.type][0]

    @property
    def media_type(self):
        return TYPES[self.type][1]


def inspect(path, name, limits) -> FileInfo:
    with open(path, "rb") as stream:
        head = stream.read(8192)
    if not head:
        raise RejectedFile("empty_file")
    if b"%PDF-" in head[:1024]:
        return FileInfo("pdf")
    if head.startswith(b"PK\x03\x04"):
        return _zip(path, limits)
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return _ole(path)
    if head.startswith(b"{\\rtf"):
        return FileInfo("rtf")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return FileInfo("png")
    if head.startswith(b"\xff\xd8\xff"):
        return FileInfo("jpg")
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return FileInfo("tiff")
    if head.startswith((b"MZ", b"\x7fELF", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"#!")):
        raise RejectedFile("executable")
    if HTML_START.search(head):
        return FileInfo("html")
    if b"\x00" in head or head.lstrip().startswith((b"<?xml", b"<svg")):
        raise RejectedFile("unsupported_type", "contents do not match any supported document type")
    return FileInfo("csv" if name.lower().endswith(".csv") else "txt")


def _zip(path, limits):
    """Office files are ZIP archives. Read only the table of contents; nothing is unpacked here."""
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            total = packed = 0
            for entry in entries:
                total += entry.file_size
                packed += entry.compress_size
                if entry.flag_bits & 1:
                    raise RejectedFile("encrypted")
                if entry.filename.startswith(("/", "\\")) or ".." in re.split(r"[/\\]", entry.filename):
                    raise RejectedFile("unsafe_archive", "contains a path outside the archive")
            if len(entries) > limits.max_zip_entries or total > limits.max_unpacked_bytes:
                raise RejectedFile("decompression_bomb", f"{len(entries):,} entries, {total:,} bytes unpacked")
            if total > 10_000_000 and total > limits.max_compression_ratio * max(packed, 1):
                raise RejectedFile("decompression_bomb", f"compression ratio {total // max(packed, 1)}")
            names = {entry.filename for entry in entries}
            kind = next((k for part, k in (("word/", "docx"), ("xl/", "xlsx"), ("ppt/", "pptx"))
                         if any(n.startswith(part) for n in names)), None)
            if kind and "[Content_Types].xml" in names:
                macros = any(n.lower().endswith("vbaproject.bin") for n in names)
                return FileInfo(kind, ["contains macros; do not open the original with macros enabled"] if macros else [])
            if "mimetype" in names and archive.getinfo("mimetype").file_size < 200 and \
                    archive.read("mimetype").strip() == TYPES["odt"][1].encode():
                return FileInfo("odt")
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, ValueError, EOFError, OSError) as error:
        raise RejectedFile("damaged_file", type(error).__name__) from None
    raise RejectedFile("unsupported_type", "ZIP archives of other files are not unpacked")


def _ole(path):
    """Older Office files. The stream names in the file's directory tell them apart."""
    names = {"WordDocument": "doc", "Workbook": "xls", "PowerPoint Document": "ppt"}
    found, macros, tail = None, False, b""
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            block = tail + block
            found = found or next((kind for name, kind in names.items() if name.encode("utf-16-le") in block), None)
            macros = macros or "_VBA_PROJECT".encode("utf-16-le") in block
            tail = block[-64:]
    if not found:
        raise RejectedFile("unsupported_type", "not a Word, Excel or PowerPoint file")
    return FileInfo(found, ["contains macros; do not open the original with macros enabled"] if macros else [])


# ------------------------------------------------------------------ private information
def privacy_signals(text):
    """Signs that a document holds personal records. A person must decide; this only draws attention to it."""
    signals = []
    numbers = len(re.findall(r"(?<!\d)(?!000|666|9\d\d)\d{3}-(?!00)\d\d-(?!0000)\d{4}(?!\d)", text))
    if numbers >= 3:
        signals.append(f"{numbers} numbers formatted like Social Security numbers")
    if len(re.findall(r"(?i)\bstudent (?:id|number)\b\W{0,5}\d{4,}", text)) >= 3:
        signals.append("several student ID numbers")
    if len(re.findall(r"(?i)\b(?:date of birth|dob)\b\W{0,5}\d{1,2}[/-]\d", text)) >= 3:
        signals.append("several dates of birth")
    return signals
