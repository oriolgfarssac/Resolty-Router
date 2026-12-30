"""Plain text from project files, so models without native document reading can still use them.

The App sends a signed link to a stored file; the Router downloads it like any attachment and extracts its text in
a separate, short-lived Python process. Files are untrusted: the child has a time limit, a memory limit on Linux,
caps on pages, characters and unzipped size, and refuses XML with a DOCTYPE. A crash or a hang there ends only that
process, never the Router or a conversation it is serving. Only text is extracted: layouts, charts and scanned pages
stay readable only by models that take the original file.

Run as a script, it reads {"mime": ...} and the file from stdin and writes the result as JSON to stdout.
"""
import asyncio
import io
import json
import os
import re
import sys
import zipfile
from xml.etree import ElementTree

MAX_CHARS = 300_000
MAX_PAGES = 300
MAX_UNZIPPED = 60 * 1024 * 1024
MAX_PART = 25 * 1024 * 1024
MAX_ENTRIES = 3_000
MAX_ROWS = 5_000


def _setting(name, default, low, high):
    """A whole number from the environment, within its bounds; the default when unset or invalid."""
    try:
        value = int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default
    return min(max(value, low), high)


# EXTRACTION_MAX_CONCURRENT extractions run at once per Router instance (default 2); others wait their turn,
# for at most EXTRACTION_QUEUE_SECONDS, instead of competing with conversations for CPU and memory.
CONCURRENT = _setting("EXTRACTION_MAX_CONCURRENT", 2, 1, 8)
QUEUE_SECONDS = _setting("EXTRACTION_QUEUE_SECONDS", 20, 1, 60)
SECONDS = _setting("EXTRACTION_TIMEOUT_SECONDS", 25, 5, 60)
MEMORY_BYTES = _setting("EXTRACTION_MEMORY_MB", 768, 256, 2048) * 1024 * 1024
SLOTS = asyncio.Semaphore(CONCURRENT)

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
TEXT = {"text/plain", "text/csv", "text/tab-separated-values"}
SUPPORTED = {"application/pdf", DOCX, XLSX, PPTX, *TEXT}

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class Refused(Exception):
    """The file can't be read safely, or has nothing to read."""


def _clean(text):
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    # Tabs separate spreadsheet cells, so they stay.
    text = re.sub(r"[ \f\v\u00a0]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class _Archive:
    """An Office file's ZIP, read with limits on entries, total and per-part size."""

    def __init__(self, data):
        try:
            self.zip = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise Refused("damaged") from None
        entries = self.zip.infolist()
        if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_UNZIPPED:
            raise Refused("too_large")
        self.names = {entry.filename for entry in entries}

    def xml(self, name):
        if name not in self.names:
            return None
        with self.zip.open(name) as part:
            data = part.read(MAX_PART + 1)
        if len(data) > MAX_PART:
            raise Refused("too_large")
        # No DOCTYPE means no entity definitions, so nothing can expand or reach outside the file.
        if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            raise Refused("unsafe")
        try:
            return ElementTree.fromstring(data)
        except ElementTree.ParseError:
            raise Refused("damaged") from None


def _numbered(names, prefix):
    found = [(int(match.group(1)), name) for name in names if (match := re.fullmatch(re.escape(prefix) + r"(\d+)\.xml", name))]
    return [name for _, name in sorted(found)]


def _pdf(data):
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Refused("encrypted")
        pages = reader.pages
        total = len(pages)
        return [(index + 1, pages[index].extract_text() or "") for index in range(min(total, MAX_PAGES))], total > MAX_PAGES
    except Refused:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
        raise Refused("damaged") from None


def _docx(data):
    root = _Archive(data).xml("word/document.xml")
    if root is None:
        raise Refused("damaged")
    lines = []
    for paragraph in root.iter(W + "p"):
        parts = []
        for node in paragraph.iter():
            if node.tag == W + "t" and node.text:
                parts.append(node.text)
            elif node.tag == W + "tab":
                parts.append("\t")
            elif node.tag in (W + "br", W + "cr"):
                parts.append("\n")
        lines.append("".join(parts))
    return [(None, "\n".join(lines))], False


def _pptx(data):
    archive = _Archive(data)
    slides = _numbered(archive.names, "ppt/slides/slide")
    pages = []
    for number, name in enumerate(slides[:MAX_PAGES], start=1):
        root = archive.xml(name)
        texts = [] if root is None else [
            "".join(node.text or "" for node in paragraph.iter(A + "t")) for paragraph in root.iter(A + "p")]
        pages.append((number, "\n".join(text for text in texts if text.strip())))
    return pages, len(slides) > MAX_PAGES


def _column(reference):
    letters = re.match(r"[A-Z]+", reference or "")
    index = 0
    for letter in letters.group(0) if letters else "A":
        index = index * 26 + ord(letter) - 64
    return index


def _xlsx(data):
    archive = _Archive(data)
    shared = []
    strings = archive.xml("xl/sharedStrings.xml")
    if strings is not None:
        shared = ["".join(node.text or "" for node in item.iter(S + "t")) for item in strings.iter(S + "si")]
    names = []
    workbook = archive.xml("xl/workbook.xml")
    if workbook is not None:
        names = [sheet.get("name") or "" for sheet in workbook.iter(S + "sheet")]
    sheets = _numbered(archive.names, "xl/worksheets/sheet")
    pages, rows_left, cut = [], MAX_ROWS, False
    for number, name in enumerate(sheets[:MAX_PAGES], start=1):
        root = archive.xml(name)
        lines = []
        for row in [] if root is None else root.iter(S + "row"):
            if rows_left <= 0:
                cut = True
                break
            rows_left -= 1
            cells = {}
            for cell in row.iter(S + "c"):
                value = cell.find(S + "v")
                inline = cell.find(S + "is")
                if cell.get("t") == "s" and value is not None and (value.text or "").isdigit():
                    position = int(value.text)
                    text = shared[position] if position < len(shared) else ""
                elif inline is not None:
                    text = "".join(node.text or "" for node in inline.iter(S + "t"))
                else:
                    text = value.text if value is not None and value.text else ""
                if text:
                    cells[_column(cell.get("r"))] = text.replace("\t", " ").replace("\n", " ")
            if cells:
                lines.append("\t".join(cells.get(column, "") for column in range(1, max(cells) + 1)))
        title = names[number - 1] if number - 1 < len(names) and names[number - 1] else "Sheet " + str(number)
        pages.append((number, "Sheet: " + title + "\n" + "\n".join(lines)))
    return pages, cut or len(sheets) > MAX_PAGES


def _text(data):
    try:
        return [(None, data.decode("utf-8").removeprefix("\ufeff"))], False
    except UnicodeDecodeError:
        raise Refused("damaged") from None


READERS = {"application/pdf": _pdf, DOCX: _docx, PPTX: _pptx, XLSX: _xlsx, **{mime: _text for mime in TEXT}}


def extract(mime, data):
    """{"status": "ready", "pages": [{"page", "text"}], "chars", "truncated"} or {"status": <reason>}."""
    reader = READERS.get(mime)
    if reader is None:
        return {"status": "unsupported"}
    try:
        pages, truncated = reader(data)
    except Refused as refused:
        return {"status": str(refused)}
    result, chars = [], 0
    for page, text in pages:
        text = _clean(text)
        if not text:
            continue
        if chars + len(text) > MAX_CHARS:
            text, truncated = text[:MAX_CHARS - chars], True
        result.append({"page": page, "text": text})
        chars += len(text)
        if chars >= MAX_CHARS:
            break
    # A PDF of scanned pages has no text layer: it needs a model that reads the original.
    if chars < 20:
        return {"status": "no_text"}
    return {"status": "ready", "pages": result, "chars": chars, "truncated": truncated}


def _limit_child():
    """In the child, before it runs: a memory ceiling and a lower CPU priority, so replies being streamed stay first."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    except (ImportError, ValueError, OSError):
        pass
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass


async def extract_isolated(mime, data, seconds=SECONDS):
    """`extract` in a child process that is killed when it runs out of time or memory."""
    if mime not in SUPPORTED:
        return {"status": "unsupported"}
    try:
        await asyncio.wait_for(SLOTS.acquire(), QUEUE_SECONDS)
    except asyncio.TimeoutError:
        return {"status": "busy"}
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, __file__, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, preexec_fn=_limit_child if sys.platform != "win32" else None)
        header = json.dumps({"mime": mime}).encode() + b"\n"
        try:
            output, _ = await asyncio.wait_for(process.communicate(header + data), seconds)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            return {"status": "timeout"}
    finally:
        SLOTS.release()
    if process.returncode != 0:
        return {"status": "failed"}
    try:
        result = json.loads(output)
    except ValueError:
        return {"status": "failed"}
    return result if isinstance(result, dict) and isinstance(result.get("status"), str) else {"status": "failed"}


if __name__ == "__main__":
    stdin = sys.stdin.buffer
    request = json.loads(stdin.readline())
    sys.stdout.write(json.dumps(extract(request.get("mime"), stdin.read())))
