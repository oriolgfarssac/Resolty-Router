"""Narrow, local edits on copies of authorized original files."""

import base64
import re
from decimal import Decimal
from io import BytesIO

from docx import Document
from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries
from pptx import Presentation
from pypdf import PdfWriter
from pypdf._configuration import apply_configuration
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject

from document_inputs import MAX_PARTS, PDF_LIMITS, DocumentInputError, all_shapes, deadline, pdf_reader
from office_inputs import MAX_FILE_BYTES, OfficeInputError, validate_archive
from spreadsheet_ingest import number

FORMATS = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
ACTIVE_PDF = {"/AA", "/JS", "/JavaScript", "/Launch", "/OpenAction", "/RichMedia", "/XFA", "/EmbeddedFiles",
              "/FileAttachment", "/EF", "/SubmitForm", "/ImportData", "/GoToR", "/GoToE", "/Movie", "/Sound",
              "/Rendition", "/AcroForm", "/3D", "/RichMediaContent"}
SAFE_TEXT = re.compile(r"[\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]+")
RANGE = re.compile(r"[A-Z]{1,3}[1-9]\d{0,5}(?::[A-Z]{1,3}[1-9]\d{0,5})?")


def verify_pdf_graph(root, check):
    seen = set()
    stack = [root]
    inspected = 0
    while stack:
        inspected += 1
        if inspected > 25_000:
            raise DocumentInputError("The PDF structure exceeds the safe edit limit.")
        if not inspected % 256:
            check()
        item = stack.pop()
        if isinstance(item, IndirectObject):
            key = (item.idnum, item.generation)
            if key in seen:
                continue
            seen.add(key)
            item = item.get_object()
        if isinstance(item, DictionaryObject):
            if ACTIVE_PDF & item.keys():
                raise DocumentInputError("PDFs with actions, forms, or embedded files cannot be edited.")
            stack.extend(item.values())
        elif isinstance(item, ArrayObject):
            stack.extend(item)
        elif isinstance(item, NameObject) and item in ACTIVE_PDF:
            raise DocumentInputError("PDFs with actions, forms, or embedded files cannot be edited.")


def edit_pdf(content, action, out, check):
    pages = action.get("pages")
    if (action.keys() != {"op", "pages"} or action["op"] not in {"select_pages", "remove_pages"}
            or not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PARTS
            or any(type(page) is not int or not 1 <= page <= MAX_PARTS for page in pages)
            or len(set(pages)) != len(pages)):
        raise DocumentInputError("Specify a bounded list of distinct PDF page numbers.")
    with apply_configuration(**PDF_LIMITS), BytesIO(content) as source:
        reader = pdf_reader(source)
        verify_pdf_graph(reader.root_object, check)
        total = len(reader.pages)
        if any(page > total for page in pages):
            raise DocumentInputError("A requested page is outside the PDF.")
        removed = set(pages) if action["op"] == "remove_pages" else None
        selected = pages if removed is None else [page for page in range(1, total + 1) if page not in removed]
        if not selected:
            raise DocumentInputError("The edit must keep at least one PDF page.")
        writer = PdfWriter()
        for page in selected:
            check()
            writer.add_page(reader.pages[page - 1])
        writer.write(out)
        out.seek(0)
        if len(pdf_reader(out).pages) != len(selected):
            raise DocumentInputError("The edited PDF could not be verified.")
        return {"pages": selected, "original_pages": total}


def word_paragraphs(container, check):
    from docx.table import Table

    for block in container.iter_inner_content():
        check()
        if isinstance(block, Table):
            for row in block.rows:
                for cell in row.cells:
                    yield from word_paragraphs(cell, check)
        else:
            yield block


def slide_paragraphs(slide, check):
    for shape in all_shapes(slide.shapes):
        check()
        if shape.has_text_frame:
            yield from shape.text_frame.paragraphs
        elif shape.has_table:
            for row in shape.table.rows:
                for cell in row.cells:
                    yield from cell.text_frame.paragraphs


def text_runs(kind, document, target, check):
    if kind == "docx":
        if target is not None:
            raise DocumentInputError("A Word text edit uses the document body.")
        paragraphs = word_paragraphs(document, check)
    else:
        if target is not None and (type(target) is not int or not 1 <= target <= len(document.slides)):
            raise DocumentInputError("The requested slide is outside the presentation.")
        slides = document.slides if target is None else [document.slides[target - 1]]
        paragraphs = (paragraph for slide in slides for paragraph in slide_paragraphs(slide, check))
    for paragraph in paragraphs:
        check()
        yield from paragraph.runs


def edit_text(kind, content, action, out, check):
    old, new, every = action.get("find"), action.get("replace"), action.get("all", False)
    if (action.keys() - {"op", "find", "replace", "all", "slide"} or action.get("op") != "replace_text"
            or not isinstance(old, str) or not 1 <= len(old) <= 500 or not SAFE_TEXT.fullmatch(old)
            or not isinstance(new, str) or len(new) > 500 or (new and not SAFE_TEXT.fullmatch(new))
            or type(every) is not bool):
        raise DocumentInputError("Provide exact text and a bounded plain-text replacement.")
    loader = Document if kind == "docx" else Presentation
    doc = loader(BytesIO(content))
    target = action.get("slide")
    runs = []
    count = 0
    seen = set()
    for run in text_runs(kind, doc, target, check):
        if run._r in seen:
            continue
        seen.add(run._r)
        matches = run.text.count(old)
        if not matches:
            continue
        if kind == "docx" and any(child.tag.rsplit("}", 1)[-1] not in {"rPr", "t"} for child in run._r):
            raise DocumentInputError("Matched text shares a run with embedded content and cannot be replaced safely.")
        count += matches
        if count > 100 or count > 1 and not every:
            raise DocumentInputError("The text occurs more than once. Request all matches or narrow the edit.")
        runs.append((run, run.text.replace(old, new)))
    if not runs:
        raise DocumentInputError("No matching text was found in a single formatted run.")
    for run, replacement in runs:
        run.text = replacement
    doc.save(out)
    out.seek(0)
    verified = loader(out)
    texts = {run.text for run in text_runs(kind, verified, target, check)}
    if any(replacement and replacement not in texts for _, replacement in runs):
        raise DocumentInputError("The revised document could not be verified.")
    return {"changes": count, **({"slide": target} if target else {})}


def edit_workbook(content, action, out, check):
    square, sheet, factor = action.get("range"), action.get("sheet"), action.get("factor")
    if (action.keys() != {"op", "sheet", "range", "factor"} or action.get("op") != "scale_range"
            or not isinstance(sheet, str) or not isinstance(square, str) or not RANGE.fullmatch(square)
            or not isinstance(factor, str)):
        raise DocumentInputError("Supply a worksheet, an A1 range and a decimal multiplier.")
    multiplier = Decimal(number(factor))
    first_col, first_row, last_col, last_row = range_boundaries(square)
    if (not 1 <= first_col <= last_col <= 512 or not 1 <= first_row <= last_row <= 120_000
            or (last_col - first_col + 1) * (last_row - first_row + 1) > 5_000 or abs(multiplier) > 1_000):
        raise DocumentInputError("The range or multiplier exceeds the safe edit limit.")
    book = load_workbook(BytesIO(content), keep_links=False, rich_text=True)
    try:
        if sheet not in book.sheetnames:
            raise DocumentInputError("The requested worksheet was not found.")
        worksheet = book[sheet]
        changes = {}
        for row in worksheet.iter_rows(min_row=first_row, max_row=last_row, min_col=first_col, max_col=last_col):
            check()
            for cell in row:
                if cell.value is None:
                    continue
                if cell.data_type != "n" or type(cell.value) not in {int, float}:
                    raise DocumentInputError("The selected range includes nonnumeric cells or formulas.")
                result = Decimal(str(cell.value)) * multiplier
                if result and (not -300 <= result.adjusted() <= 300 or len(result.normalize().as_tuple().digits) > 15):
                    raise DocumentInputError("The edit would exceed Excel's numeric precision.")
                cell.value = result
                changes[cell.coordinate] = result
        if not changes:
            raise DocumentInputError("The selected range contains no numeric cells.")
        book.calculation.fullCalcOnLoad = True
        book.save(out)
    finally:
        book.close()
    out.seek(0)
    verified = load_workbook(out, read_only=False, keep_links=False)
    try:
        if any(Decimal(str(verified[sheet][coordinate].value)) != value for coordinate, value in changes.items()):
            raise DocumentInputError("The revised workbook could not be verified.")
    finally:
        verified.close()
    return {"changes": len(changes), "sheet": sheet, "range": square, "recalculate_on_open": True}


def transform(kind, content, operation):
    check = deadline()
    try:
        if kind != "pdf":
            validate_archive(kind, content)
        with BytesIO() as output:
            if kind == "pdf":
                summary = edit_pdf(content, operation, output, check)
            elif kind == "xlsx":
                summary = edit_workbook(content, operation, output, check)
            else:
                summary = edit_text(kind, content, operation, output, check)
            check()
            raw = output.getvalue()
            if not raw or len(raw) > MAX_FILE_BYTES:
                raise DocumentInputError("The edited file exceeds the 1 MiB output limit.")
            return {"artifact": {"name": "edited-document." + kind, "mime": FORMATS[kind], "size": len(raw),
                                 "base64": base64.b64encode(raw).decode()}, "change": summary}
    except (TimeoutError, OfficeInputError, DocumentInputError):
        raise
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError, PyPdfError, RecursionError):
        raise DocumentInputError("The original could not be safely edited and verified.") from None
