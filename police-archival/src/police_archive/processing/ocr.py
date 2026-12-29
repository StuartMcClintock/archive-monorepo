"""Text recognition for scanned pages, inside the offline processor.

Both libraries run in this process, because the worker may start neither programs nor threads.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

LANGUAGE_DATA = Path("/usr/share/tesseract-ocr/5/tessdata")  # From Debian, in the image.
LANGUAGE = "eng"
DPI = 200
MAX_PIXELS = 12_000_000  # A page can claim to be any size. A letter page has 3.7 million.
PAGE_TIMEOUT_MS = 30_000


def available() -> bool:
    return (LANGUAGE_DATA / f"{LANGUAGE}.traineddata").is_file()


def read_pages(
    source: Path, numbers: list[int], seconds: float | None = None
) -> dict[int, tuple[str, int]]:
    """{page number from 0: (text, confidence from 0 to 100)}, without pages that took too long.

    No page is begun once the seconds have passed.
    """
    started = time.monotonic()
    os.environ["OMP_THREAD_LIMIT"] = "1"  # Before the import, which reads it.
    import pypdfium2
    import tesserocr

    found = {}
    with (
        pypdfium2.PdfDocument(source) as document,
        # Keeps the entries of a log on their own lines. The default mode reads down each column.
        tesserocr.PyTessBaseAPI(
            path=str(LANGUAGE_DATA), lang=LANGUAGE, psm=tesserocr.PSM.SINGLE_COLUMN
        ) as reader,
    ):
        for number in numbers:
            if seconds is not None and time.monotonic() - started >= seconds:
                break
            page = document[number]
            width, height = page.get_size()
            scale = min(DPI / 72, (MAX_PIXELS / max(width * height, 1)) ** 0.5)
            image = page.render(scale=scale, grayscale=True)
            reader.SetImageBytes(
                bytes(image.buffer), image.width, image.height, 1, image.stride
            )
            reader.SetSourceResolution(max(70, round(scale * 72)))
            if reader.Recognize(PAGE_TIMEOUT_MS):
                found[number] = (reader.GetUTF8Text(), reader.MeanTextConf())
            image.close()
            page.close()
    return found
