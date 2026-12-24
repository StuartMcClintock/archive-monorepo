"""Convert one file, then exit.

    PDF and images   OCRmyPDF for pages without text, then Docling
    DOCX, XLSX, PPTX, HTML, CSV   Docling
    DOC, XLS, PPT, RTF, ODT       Apache Tika to HTML, then Docling
    anything Docling cannot read  Tika's plain text, reported as partial
"""
import glob
import json
import os
import resource
import subprocess
import sys
from importlib.metadata import version

CPU_SECONDS = int(os.environ.get("JOB_CPU_SECONDS", "1800"))
MAX_WRITTEN = 1_500_000_000
MAX_PAGES = int(os.environ.get("MAX_PAGES", "1500"))
MAX_TEXT = 20_000_000
MIN_PAGE_TEXT = 20
LANGUAGES = os.environ.get("OCR_LANGUAGES", "eng+spa")
TIKA = "/opt/tika/tika-app.jar"


class Job:
    def __init__(self, folder, path, kind):
        self.folder, self.path, self.kind = folder, path, kind
        self.tools, self.limitations, self.pages = [], [], None
        self.incomplete = False

    def missing(self, note):
        self.limitations.append(note)
        self.incomplete = True


def run_tool(command, seconds):
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=seconds)


# ------------------------------------------------------------------ PDF pages without text
def pages_without_text(path):
    import pypdfium2
    document = pypdfium2.PdfDocument(path)
    try:
        empty = []
        for number in range(len(document)):
            page = document[number]
            text = page.get_textpage()
            if len("".join(text.get_text_range().split())) < MIN_PAGE_TEXT:
                empty.append(number + 1)
            text.close()
            page.close()
        return empty, len(document)
    finally:
        document.close()


def listed(numbers):
    return ", ".join(map(str, numbers[:20])) + (f" and {len(numbers) - 20} more" if len(numbers) > 20 else "")


def recognize(job):
    """Add a text layer where one is missing. The archived original is never changed; this works on a copy."""
    image = job.kind != "pdf"
    before, job.pages = ([1], 1) if image else pages_without_text(job.path)
    if job.pages > MAX_PAGES:
        job.missing(f"only the first {MAX_PAGES} of {job.pages} pages were read")
    if not before:
        return
    output = os.path.join(job.folder, "ocr.pdf")
    command = ["ocrmypdf", "--skip-text", "--output-type", "pdf", "--optimize", "0", "-l", LANGUAGES, "--jobs", "2", "--tesseract-timeout", "120",
               "--max-image-mpixels", "250", "--quiet"] + (["--image-dpi", "300"] if image else []) + [job.path, output]
    try:
        done = run_tool(command, 400)
        code = done.returncode
    except subprocess.TimeoutExpired:
        code = "timeout"
    if code != 0 or not os.path.exists(output):
        job.missing(f"text recognition failed ({code}); pages without text: {listed(before)}")
        return
    job.tools.append(("ocrmypdf", version("ocrmypdf")))
    job.path, job.kind = output, "pdf"
    after, job.pages = pages_without_text(output)
    read = [n for n in before if n not in after]
    if read:
        job.limitations.append(f"read by text recognition, which makes mistakes: page {listed(read)}")
    if after:
        # Blank and picture-only pages are common, so this is a note rather than a sign of failure.
        job.limitations.append(f"no text found on page {listed(after)}")


# ------------------------------------------------------------------ Docling and Tika
def docling(job, path):
    from docling.datamodel.base_models import ConversionStatus, InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption
    options = PdfPipelineOptions(do_ocr=False, do_table_structure=True, artifacts_path=os.environ["DOCLING_ARTIFACTS_PATH"])
    options.document_timeout = 400
    converter = DocumentConverter(
        allowed_formats=[InputFormat.PDF, InputFormat.DOCX, InputFormat.XLSX, InputFormat.PPTX, InputFormat.HTML, InputFormat.CSV],
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
    result = converter.convert(path, raises_on_error=False, **({"page_range": (1, MAX_PAGES)} if job.pages and job.pages > MAX_PAGES else {}))
    if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS):
        raise RuntimeError("; ".join(e.error_message for e in result.errors)[:300] or "conversion failed")
    if result.status == ConversionStatus.PARTIAL_SUCCESS:
        job.missing("some parts could not be converted: " + "; ".join(e.error_message for e in result.errors)[:300])
    markdown, document = result.document.export_to_markdown(), result.document.export_to_dict()
    if not markdown.strip():
        raise RuntimeError("no text was found")
    job.tools.append(("docling", version("docling")))
    return markdown, document


def tika(job, path, form):
    done = run_tool(["java", "-Xmx1500m", "-Djava.awt.headless=true", f"-Djava.io.tmpdir={job.folder}", "-jar", TIKA, f"--{form}", "--encoding=UTF-8", path], 300)
    text = done.stdout.decode("utf-8", "replace")
    if done.returncode != 0 or not text.strip():
        raise RuntimeError("Tika found no text")
    if ("tika", os.environ.get("TIKA_VERSION", "unknown")) not in job.tools:
        job.tools.append(("tika", os.environ.get("TIKA_VERSION", "unknown")))
    return text


def plain(path):
    with open(path, "rb") as stream:
        data = stream.read()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def convert(job):
    if job.kind == "txt":
        text = plain(job.path)
        job.tools.append(("plain-text", "1"))
        return text, {"text": text}
    original = job.path
    try:
        if job.kind in ("pdf", "png", "jpg", "tiff"):
            recognize(job)
        if job.kind in ("doc", "xls", "ppt", "odt", "rtf"):
            path = os.path.join(job.folder, "tika.html")
            with open(path, "w", encoding="utf-8") as out:
                out.write(tika(job, job.path, "html"))
            return docling(job, path)
        return docling(job, job.path)
    except Exception as error:
        reason = f"{type(error).__name__}: {error}"[:300]
    text = tika(job, original if job.kind != "pdf" else job.path, "text")
    job.missing(f"headings and tables were lost, because the main converter failed ({reason})")
    return text, {"text": text}


def main(folder):
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_WRITTEN, MAX_WRITTEN))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ["TMPDIR"] = folder
    path = glob.glob(os.path.join(folder, "input.*"))[0]
    job = Job(folder, path, path.rsplit(".", 1)[-1])
    try:
        markdown, document = convert(job)
        if len(markdown) > MAX_TEXT:
            markdown, document = markdown[:MAX_TEXT], None
            job.missing("the text was cut because it is very long")
        status = "partial" if job.incomplete else "complete"
    except Exception as error:
        markdown, document, status = "", None, "failed"
        job.limitations.append(f"{type(error).__name__}: {error}"[:300])
    answer = {"status": status, "tool": " + ".join(name for name, _ in job.tools) or None,
              "tool_version": ", ".join(f"{name} {number}" for name, number in job.tools) or None,
              "markdown": markdown, "document": document, "limitations": job.limitations, "pages": job.pages}
    with open(os.path.join(folder, "answer.json"), "w", encoding="utf-8") as out:
        json.dump(answer, out)


if __name__ == "__main__":
    main(sys.argv[1])
