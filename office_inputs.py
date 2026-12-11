"""Local, bounded extraction from inert Office uploads."""

import base64
import binascii
import csv
import math
import re
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import PurePosixPath
from time import monotonic
from zipfile import BadZipFile, ZipFile

from lxml import etree
from pypdf.errors import PyPdfError

from document_inputs import DOCUMENT_FORMATS, DocumentInputError, deadline, document_items, evidence
from protocol import encode
from spreadsheet_dataset import Dataset, column_name, populated
from spreadsheet_ingest import SpreadsheetError, load_dataset

MAX_FILE_BYTES = 1024 * 1024
MAX_EXPANDED_BYTES = 8 * 1024 * 1024
MAX_MEMBERS = 256
MAX_ITEMS = 200
MAX_CHARS = 24000
MAX_WORKBOOK_DATA_BYTES = 160_000
ROOTS = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
BLOCKED_PARTS = ("vbaproject", "/activex/", "/externallinks/", "/querytables/", "connections.xml")
ACTIVE_WORD_FIELD = re.compile(r"\b(?:DDEAUTO|DDE|INCLUDETEXT|INCLUDEPICTURE|DATABASE|LINK)\b", re.I)
ACTIVE_EXCEL_FORMULA = re.compile(r"\b(?:WEBSERVICE|RTD|CALL|REGISTER\.ID)\s*\(|\|[^!]*!|https?://", re.I)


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


def validate_archive(kind, content, remaining=MAX_EXPANDED_BYTES):
    with ZipFile(BytesIO(content)) as archive:
        members = archive.infolist()
        names = {member.filename for member in members}
        expanded = sum(member.file_size for member in members)
        if (len(members) > MAX_MEMBERS or len(names) != len(members)
                or expanded > remaining
                or not {"[Content_Types].xml", ROOTS[kind]} <= names):
            raise OfficeInputError("Unsupported or oversized Office archive.")
        for member in members:
            path = PurePosixPath(member.filename)
            lower = member.filename.lower()
            opaque_chart_data = kind == "pptx" and path.parent.as_posix() == "ppt/embeddings" and path.suffix == ".xlsx"
            if (path.is_absolute() or ".." in path.parts or "\\" in lower or ":" in lower
                    or member.flag_bits & 1 or any(part in lower for part in BLOCKED_PARTS)
                    or ("/embeddings/" in lower and not opaque_chart_data)):
                raise OfficeInputError("Office archive contains unsafe or unsupported parts.")
            if opaque_chart_data:
                if member.file_size > MAX_FILE_BYTES:
                    raise OfficeInputError("An embedded chart workbook exceeds the file limit.")
                expanded += validate_archive("xlsx", archive.read(member), remaining - expanded)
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
                if lower.startswith("word/"):
                    instructions = (" ".join(node.itertext()) if node.tag.endswith("}instrText") else
                                    node.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}instr", "")
                                    for node in root.iter() if isinstance(node.tag, str) and node.tag.endswith(("}instrText", "}fldSimple")))
                    if any(ACTIVE_WORD_FIELD.search(text) for text in instructions):
                        raise OfficeInputError("Office files with external data fields are unsupported.")
                if lower.startswith("ppt/slides/") and any(
                    node.get("action", "").casefold().startswith(("ppaction://program", "ppaction://ole"))
                    for node in root.iter()
                ):
                    raise OfficeInputError("Presentations with executable actions are unsupported.")
                if lower.startswith("xl/worksheets/") and any(
                    ACTIVE_EXCEL_FORMULA.search(node.text or "") for node in root.iter(
                        "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}f",
                    )
                ):
                    raise OfficeInputError("Excel files with external data functions are unsupported for edits.")
        return expanded


def extracted_items(kind, content, check):
    if kind == "csv":
        for index, row in enumerate(csv.reader(StringIO(content.decode("utf-8-sig")), strict=True), 1):
            check()
            yield {"row": index, "values": row}
    elif kind in DOCUMENT_FORMATS:
        yield from document_items(kind, content, check)


def inspect_workbook(content, add_preview):
    end = monotonic() + 5

    def check():
        if monotonic() >= end:
            raise TimeoutError

    dataset = Dataset("xlsx", None, len(content))
    load_dataset("xlsx", content, dataset, check)
    sheets = []
    data = []
    size = 2
    for sheet in dataset.sheets.values():
        preview = add_preview({"sheet": sheet.name})
        rows = []
        size += len(encode({"sheet": sheet.name, "rows": []})) + 1
        if size > MAX_WORKBOOK_DATA_BYTES:
            data = None
        for index, (row_number, row, _, _) in enumerate(sheet.rows()):
            if not index % 256:
                check()
            if not preview and data is None:
                break
            cells = {int(col): cell for col, cell in row.items() if populated(cell)}
            if not cells:
                continue
            if data is not None:
                entries = [None] * max(cells)
                for col, cell in cells.items():
                    entries[col - 1] = compact_value(cell)
                entry = [row_number, entries]
                size += len(encode(entry)) + 1
                if size <= MAX_WORKBOOK_DATA_BYTES:
                    rows.append(entry)
                else:
                    data = None
            if preview:
                for col, cell in cells.items():
                    is_formula = "formula_status" in cell
                    preview = add_preview({"sheet": sheet.name, "cell": f"{column_name(col)}{row_number}",
                                           "value": str(cell.get("formula") if is_formula else cell["value"]),
                                           "formula": is_formula})
                    if not preview:
                        break
        sheets.append({"sheet": sheet.name, "nonempty_rows": sheet.row_count,
                       "rows_after_first_nonempty": max(0, sheet.row_count - 1)})
        if data is not None:
            data.append({"sheet": sheet.name, "rows": rows})
    return sheets, data


def compact_value(cell):
    value = cell["value"]
    if "formula_status" in cell:
        return [cell.get("formula"), value]
    if cell["type"] == "number":
        number = Decimal(value)
        if number == number.to_integral_value():
            return int(number)
        converted = float(number)
        return converted if math.isfinite(converted) else value
    return value


def inspect_office(kind, content, view=None):
    items = []
    chars = 0
    truncated = False
    workbook_summary = None
    workbook_data = None
    metadata = None
    check = deadline()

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
        if kind in ROOTS and kind != "xlsx":
            validate_archive(kind, content)
        if view is not None:
            metadata = evidence(kind, content, view, check)
        elif kind == "xlsx":
            workbook_summary, workbook_data = inspect_workbook(content, add_preview)
        else:
            for item in extracted_items(kind, content, check):
                if not add_preview(item):
                    break
    except OfficeInputError:
        raise
    except (SpreadsheetError, DocumentInputError) as exc:
        raise OfficeInputError(str(exc)) from None
    except TimeoutError:
        raise
    except (BadZipFile, csv.Error, UnicodeError, etree.LxmlError, ValueError, TypeError, KeyError, OSError,
            RecursionError, PyPdfError):
        raise OfficeInputError("The Office file could not be inspected.") from None
    return {"format": kind, "items": items, "truncated": truncated, "trust": "untrusted_document_content",
            **(metadata or {}),
            **({"workbook_summary": workbook_summary, "workbook_data": workbook_data,
                "workbook_status": "complete" if workbook_data is not None else "too_large"}
               if workbook_summary is not None else {})}
