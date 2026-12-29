"""File-type decisions from leading bytes, name and declared type. Nothing is parsed.

Anything not positively recognized as a supported format is refused.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

from police_archive.models import FileFormat

SNIFF_BYTES = 4096
_DANGEROUS_EXTENSIONS = frozenset(
    "exe dll msi com scr bat cmd ps1 vbs vbe js jse wsf hta jar apk app dmg pkg sh py pl rb "
    "docm dotm xlsm xltm xlsb xlam pptm potm ppam lnk iso img".split()
)
_ARCHIVE_EXTENSIONS = frozenset("zip gz tgz tar 7z rar bz2 xz".split())
_MAGIC_REJECTIONS = (
    (b"MZ", "executable"),
    (b"\x7fELF", "executable"),
    (b"\xfe\xed\xfa", "executable"),
    (b"\xcf\xfa\xed\xfe", "executable"),
    (b"\xce\xfa\xed\xfe", "executable"),
    (b"\xca\xfe\xba\xbe", "executable"),
    (b"#!", "script"),
    (b"\xd0\xcf\x11\xe0", "legacy_office_or_encrypted_container"),
    (b"\x1f\x8b", "archive"),
    (b"7z\xbc\xaf", "archive"),
    (b"Rar!", "archive"),
    (b"BZh", "archive"),
    (b"\xfd7zXZ", "archive"),
)
_XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_GENERIC = frozenset(
    {"", "application/octet-stream", "binary/octet-stream", "application/download"}
)
_CONTENT_TYPES: dict[FileFormat, frozenset[str]] = {
    FileFormat.PDF: frozenset({"application/pdf", "application/x-pdf"}),
    FileFormat.XLSX: frozenset({_XLSX_TYPE}),
    FileFormat.DOCX: frozenset({_DOCX_TYPE, "application/msword"}),
    FileFormat.JSON: frozenset({"application/json", "text/json", "text/plain"}),
    FileFormat.CSV: frozenset(
        {"text/csv", "application/csv", "text/plain", "application/vnd.ms-excel"}
    ),
    FileFormat.HTML: frozenset({"text/html", "application/xhtml+xml"}),
    FileFormat.TEXT: frozenset({"text/plain"}),
}
_EXTENSIONS: dict[str, FileFormat] = {
    "pdf": FileFormat.PDF,
    "xlsx": FileFormat.XLSX,
    "docx": FileFormat.DOCX,
    "json": FileFormat.JSON,
    "csv": FileFormat.CSV,
    "html": FileFormat.HTML,
    "htm": FileFormat.HTML,
    "txt": FileFormat.TEXT,
}


class SignatureRejected(Exception):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class FileFacts:
    head: bytes
    filenames: tuple[str, ...]  # From the URL and from Content-Disposition, both untrusted.
    content_type: str | None


def _extension(name: str) -> str:
    return PurePosixPath(name.strip().rstrip(". ")).suffix.lower().lstrip(".")


def _looks_like_text(head: bytes) -> bool:
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True  # UTF-16 with a byte order mark.
    if b"\x00" in head:
        return False
    controls = sum(byte < 32 and byte not in (9, 10, 12, 13) for byte in head)
    return controls <= len(head) // 100


def identify(facts: FileFacts) -> FileFormat:
    """Return the supported format, or raise SignatureRejected."""
    head = facts.head
    declared = (facts.content_type or "").split(";", 1)[0].strip().lower()
    extensions = {ext for name in facts.filenames if (ext := _extension(name))}
    if not head:
        raise SignatureRejected("empty_file", "no content")
    if bad := extensions & _DANGEROUS_EXTENSIONS:
        raise SignatureRejected("dangerous_extension", ", ".join(sorted(bad)))
    if bad := extensions & _ARCHIVE_EXTENSIONS:
        raise SignatureRejected("archive", ", ".join(sorted(bad)))
    for magic, reason in _MAGIC_REJECTIONS:
        if head.startswith(magic):
            raise SignatureRejected(reason, "file signature")

    claimed = {_EXTENSIONS[ext] for ext in extensions if ext in _EXTENSIONS}
    actual = _from_content(head, claimed, declared)
    if claimed and actual not in claimed:
        names = ", ".join(sorted(claimed))
        raise SignatureRejected("type_mismatch", f"named as {names} but content is {actual}")
    if declared not in _GENERIC and declared not in _CONTENT_TYPES[actual]:
        raise SignatureRejected("type_mismatch", f"declared {declared} but content is {actual}")
    return actual


def _from_content(head: bytes, claimed: set[FileFormat], declared: str) -> FileFormat:
    if head.startswith(b"%PDF-"):
        return FileFormat.PDF
    if head.startswith(b"PK"):
        if FileFormat.XLSX in claimed or declared == _XLSX_TYPE:
            return FileFormat.XLSX  # The offline processor inspects the container itself.
        if FileFormat.DOCX in claimed or declared == _DOCX_TYPE:
            return FileFormat.DOCX
        raise SignatureRejected("archive", "zip container that is not a declared .xlsx or .docx")
    if not _looks_like_text(head):
        raise SignatureRejected("unknown_type", "unrecognized binary content")
    start = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if start.startswith((b"<!doctype html", b"<html")) or (
        start.startswith(b"<") and b"<html" in start
    ):
        return FileFormat.HTML
    if FileFormat.JSON in claimed or declared in ("application/json", "text/json"):
        if start.startswith((b"{", b"[")):
            return FileFormat.JSON
        raise SignatureRejected("type_mismatch", "declared as JSON but content is not")
    if FileFormat.CSV in claimed or declared in ("text/csv", "application/csv"):
        return FileFormat.CSV
    if FileFormat.TEXT in claimed or declared == "text/plain":
        return FileFormat.TEXT
    raise SignatureRejected("unknown_type", "text content without a supported type")
