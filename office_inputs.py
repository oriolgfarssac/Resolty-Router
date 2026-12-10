"""Local, bounded extraction from inert Office uploads."""

import base64
import binascii
import csv
from io import BytesIO, StringIO
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from docx import Document
from lxml import etree
from openpyxl import load_workbook
from pptx import Presentation

from protocol import encode
from spreadsheet_facts import CustomerRevenue

MAX_FILE_BYTES = 1024 * 1024
MAX_EXPANDED_BYTES = 8 * 1024 * 1024
MAX_MEMBERS = 256
MAX_ITEMS = 200
MAX_CHARS = 24000
MAX_SHEETS = 32
ROOTS = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
BLOCKED_PARTS = ("vbaproject", "/activex/", "/embeddings/", "/externallinks/", "/querytables/", "connections.xml")


class OfficeInputError(ValueError):
    pass


def decode_office(value):
    if not isinstance(value, str) or len(value) > 4 * ((MAX_FILE_BYTES + 2) // 3):
        raise OfficeInputError("Office file exceeds the encoded size limit.")
    try:
        content = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise OfficeInputError("Expected standard base64 file bytes.") from None
    if not content or len(content) > MAX_FILE_BYTES:
        raise OfficeInputError("Office file exceeds the size limit or is empty.")
    return content


def validate_archive(kind, content):
    with ZipFile(BytesIO(content)) as archive:
        members = archive.infolist()
        names = {member.filename for member in members}
        if (len(members) > MAX_MEMBERS or len(names) != len(members)
                or sum(member.file_size for member in members) > MAX_EXPANDED_BYTES
                or not {"[Content_Types].xml", ROOTS[kind]} <= names):
            raise OfficeInputError("Unsupported or oversized Office archive.")
        for member in members:
            path = PurePosixPath(member.filename)
            lower = member.filename.lower()
            if (path.is_absolute() or ".." in path.parts or "\\" in lower or ":" in lower
                    or member.flag_bits & 1 or any(part in lower for part in BLOCKED_PARTS)):
                raise OfficeInputError("Office archive contains unsafe or unsupported parts.")
            if lower.endswith((".xml", ".rels")):
                root = etree.fromstring(archive.read(member), parser=etree.XMLParser(
                    resolve_entities=False, load_dtd=False, no_network=True,
                ))
                if root.getroottree().docinfo.doctype:
                    raise OfficeInputError("Office XML declarations with a DTD are unsupported.")
                if lower.endswith(".rels") and any(node.get("TargetMode", "").lower() == "external" for node in root):
                    raise OfficeInputError("Office files with external relationships are unsupported.")
                if lower == "[content_types].xml" and any(
                    "macroenabled" in node.get("ContentType", "").lower() for node in root
                ):
                    raise OfficeInputError("Macro-enabled Office files are unsupported.")


def extracted_items(kind, content):
    source = BytesIO(content)
    if kind == "csv":
        for index, row in enumerate(csv.reader(StringIO(content.decode("utf-8-sig")), strict=True), 1):
            yield {"row": index, "values": row}
    elif kind == "docx":
        document = Document(source)
        for paragraph in document.paragraphs:
            if paragraph.text:
                yield {"text": paragraph.text}
        for table in document.tables:
            for row in table.rows:
                yield {"values": [cell.text for cell in row.cells]}
    elif kind == "pptx":
        for index, slide in enumerate(Presentation(source).slides, 1):
            for shape in slide.shapes:
                if shape.has_text_frame and shape.text:
                    yield {"slide": index, "text": shape.text}
                if shape.has_table:
                    for row in shape.table.rows:
                        yield {"slide": index, "values": [cell.text for cell in row.cells]}


def inspect_workbook(content, add_preview):
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
    sheets = []
    try:
        if len(workbook.worksheets) > MAX_SHEETS:
            raise OfficeInputError("Workbook has too many worksheets for inspection.")
        for sheet in workbook.worksheets:
            count = 0
            revenue = None
            preview = add_preview({"sheet": sheet.title})
            # Row counts must work even when Excel omits or misstates the dimension record.
            sheet.reset_dimensions()
            for row_number, row in enumerate(sheet.iter_rows(), 1):
                if row_number > 10000 or len(row) > 256:
                    raise OfficeInputError("Worksheet dimensions exceed inspection limits.")
                if not any(cell.value is not None for cell in row):
                    continue
                count += 1
                if revenue is None:
                    revenue = CustomerRevenue(row)
                else:
                    revenue.add(row, row_number)
                if preview:
                    for cell in row:
                        if cell.value is not None:
                            preview = add_preview({"sheet": sheet.title, "cell": cell.coordinate,
                                                   "value": str(cell.value), "formula": cell.data_type == "f"})
                            if not preview:
                                break
            sheets.append({"sheet": sheet.title, "nonempty_rows": count, "rows_after_first_nonempty": max(0, count - 1),
                           **(revenue.result() if revenue is not None else {})})
    finally:
        workbook.close()
    return sheets


def inspect_office(kind, content):
    items = []
    chars = 0
    truncated = False
    workbook_summary = None

    def add_preview(item):
        nonlocal chars, truncated
        if not truncated:
            chars += len(encode(item))
            if len(items) >= MAX_ITEMS or chars > MAX_CHARS:
                truncated = True
            else:
                items.append(item)
        return not truncated

    try:
        if kind in ROOTS:
            validate_archive(kind, content)
        if kind == "xlsx":
            workbook_summary = inspect_workbook(content, add_preview)
        else:
            for item in extracted_items(kind, content):
                if not add_preview(item):
                    break
    except OfficeInputError:
        raise
    except (BadZipFile, csv.Error, UnicodeError, etree.LxmlError, ValueError, TypeError, KeyError, OSError):
        raise OfficeInputError("The Office file could not be inspected.") from None
    return {"format": kind, "items": items, "truncated": truncated, "trust": "untrusted_document_content",
            **({"workbook_summary": workbook_summary} if workbook_summary is not None else {})}
