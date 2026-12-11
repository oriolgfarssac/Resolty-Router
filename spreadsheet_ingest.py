"""Bounded spreadsheet readers. Cell values and workbook metadata are inert."""

import csv
import re
from datetime import datetime
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import PurePosixPath
from posixpath import normpath
from struct import error as StructError
from zipfile import BadZipFile, ZipFile
from zlib import error as CompressionError

import xlrd
from lxml import etree
from openpyxl import load_workbook
from openpyxl.styles.numbers import BUILTIN_FORMATS
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter
from openpyxl.utils.datetime import from_excel, from_ISO8601

FORMATS = ("xlsx", "xlsm", "xls", "csv", "tsv", "ods")
FILE_BYTES = 2 * 1024 * 1024
EXPANDED_BYTES = 48 * 1024 * 1024
DATA_BYTES = 40 * 1024 * 1024
MAX_ROWS = 120_000
MAX_COLUMNS = 512
MAX_CELLS = 750_000
MAX_SHEETS = 32
MAX_CELL_CHARS = 32_767
MAX_STRUCTURE = 16_384
OOXML = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
STYLE = "{urn:oasis:names:tc:opendocument:xmlns:style:1.0}"
NUMBER = "{urn:oasis:names:tc:opendocument:xmlns:datastyle:1.0}"
DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")
XML_OPTIONS = dict(resolve_entities=False, load_dtd=False, no_network=True)


class SpreadsheetError(ValueError):
    pass


class SpreadsheetLimit(SpreadsheetError):
    pass


def number(raw):
    if len(raw) > 64 or not DECIMAL.fullmatch(raw):
        raise SpreadsheetError("Invalid or unsupported spreadsheet numeric value.")
    value = Decimal(raw)
    if not -324 <= value.adjusted() <= 308 or len(value.as_tuple().digits) > 48:
        raise SpreadsheetError("Spreadsheet number is outside the supported numeric range.")
    return str(value)


def trimmed_xml(source, check):
    """Keep ancestors and the current node only during validation."""
    for index, (_, node) in enumerate(etree.iterparse(source, events=("end",), **XML_OPTIONS)):
        if not index % 4096:
            check()
        yield node
        clear_node(node)


def clear_node(node):
    node.clear()
    parent = node.getparent()
    if parent is not None:
        while node.getprevious() is not None:
            del parent[0]


def validate_zip(archive, kind, check):
    members = archive.infolist()
    names = {member.filename for member in members}
    required = {"content.xml", "mimetype"} if kind == "ods" else {"[Content_Types].xml", "xl/workbook.xml"}
    if len(members) > 512 or sum(member.file_size for member in members) > EXPANDED_BYTES:
        raise SpreadsheetLimit("Spreadsheet archive exceeds 512 members or 48 MiB expanded.")
    if len(names) != len(members) or not required <= names:
        raise SpreadsheetError("Invalid spreadsheet archive.")
    for path, limit in {"xl/sharedStrings.xml": 12 << 20, "xl/styles.xml": 1 << 20,
                        "xl/workbook.xml": 256 << 10, "styles.xml": 1 << 20,
                        "[Content_Types].xml": 256 << 10}.items():
        if path in names and archive.getinfo(path).file_size > limit:
            raise SpreadsheetLimit("Spreadsheet workbook, style, or shared string metadata exceeds its size limit.")
    for member in members:
        check()
        lower = member.filename.lower()
        parts = PurePosixPath(lower).parts
        if (PurePosixPath(lower).is_absolute() or ".." in parts or "\\" in lower or ":" in lower
                or member.flag_bits & 1 or member.compress_type not in {0, 8}
                or any(name in parts for name in ("activex", "embeddings", "externallinks", "querytables"))
                or lower.endswith("connections.xml")):
            raise SpreadsheetError("Spreadsheet contains unsafe or unsupported archive parts.")
        if lower.endswith((".xml", ".rels")):
            with archive.open(member) as source:
                for node in trimmed_xml(source, check):
                    if node.getroottree().docinfo.doctype:
                        raise SpreadsheetError("Spreadsheet XML with a DTD is unsupported.")
                    if lower.endswith(".rels") and node.get("TargetMode", "").lower() == "external":
                        raise SpreadsheetError("Spreadsheet contains an external relationship.")
    if kind == "ods" and (archive.getinfo("mimetype").file_size > 64
                          or archive.read("mimetype") != b"application/vnd.oasis.opendocument.spreadsheet"):
        raise SpreadsheetError("Invalid OpenDocument spreadsheet.")


def cell(kind, value=None, **extra):
    if isinstance(value, str) and len(value) > MAX_CELL_CHARS:
        raise SpreadsheetLimit("Spreadsheet contains a cell longer than 32,767 characters.")
    return {"type": kind, "value": value, **extra}


def excel_cell(node, book, sheet):
    style = int(node.get("s", 0))
    style_id = book._cell_styles[style].numFmtId
    fmt = (BUILTIN_FORMATS.get(style_id) if style_id < 164 else book._number_formats[style_id - 164])
    formula = node.find(OOXML + "f")
    raw = node.findtext(OOXML + "v")
    tag = node.get("t", "n")
    extra = {}
    if style:
        extra.update(style=style, number_format=fmt or "General")
    if formula is not None:
        expression = formula.text or ""
        if len(expression) > MAX_CELL_CHARS:
            raise SpreadsheetLimit("Spreadsheet formula exceeds the cell size limit.")
        extra.update(formula="=" + expression if expression else None, formula_attributes=dict(formula.attrib),
                     formula_status="cached_unverified" if raw not in (None, "") else "uncached")
    if tag == "inlineStr":
        return cell("text", rich_text(node.find(OOXML + "is")), **extra)
    if raw is None or raw == "" and tag == "n":
        return cell("blank", **extra)
    if tag == "s":
        return cell("text", sheet._shared_strings[int(raw)], **extra)
    if tag in {"str", "e"}:
        return cell("error" if tag == "e" else "text", raw, **extra)
    if tag == "b":
        if raw not in {"0", "1"}:
            raise SpreadsheetError("Invalid spreadsheet boolean value.")
        return cell("boolean", raw == "1", **extra)
    if tag == "d":
        value = from_ISO8601(raw)
        return cell("datetime", value.isoformat(), **extra) if hasattr(value, "isoformat") else cell("duration", str(value), **extra)
    if tag != "n":
        raise SpreadsheetError("Unsupported spreadsheet cell type.")
    if style in book._date_formats:
        value = from_excel(float(number(raw)), book.epoch, timedelta=style in book._timedelta_formats)
        if hasattr(value, "isoformat"):
            return cell("datetime", value.isoformat(), **extra)
        return cell("duration", str(value), **extra)
    return cell("number", number(raw), **extra)


def rich_text(node):
    if node is None:
        return ""
    return "".join(part.text or "" for part in node.xpath(
        "./s:t | ./s:r/s:t", namespaces={"s": OOXML[1:-1]},
    ))


def excel(archive, content, dataset, check):
    book = load_workbook(BytesIO(content), read_only=True, keep_vba=False, keep_links=False)
    try:
        for sheet in book.worksheets:
            target = dataset.sheet(sheet.title, sheet.sheet_state)
            row_number = 0
            with archive.open(sheet._worksheet_path) as source:
                tags = tuple(OOXML + key for key in ("row", "col", "mergeCell", "dimension"))
                for index, (_, node) in enumerate(etree.iterparse(source, events=("end",), tag=tags, **XML_OPTIONS)):
                    if not index % 256:
                        check()
                    tag = node.tag.removeprefix(OOXML)
                    if tag == "row":
                        current = int(node.get("r", row_number + 1))
                        if current <= row_number or current > 1_048_576:
                            raise SpreadsheetError("Invalid worksheet row order.")
                        row_number = current
                        cells = {}
                        column = 0
                        for item in node.findall(OOXML + "c"):
                            coordinate = item.get("r")
                            referenced_row, column = coordinate_to_tuple(coordinate) if coordinate else (current, column + 1)
                            if referenced_row != current or not 1 <= column <= 16_384 or column in cells:
                                raise SpreadsheetError("Invalid worksheet cell coordinate.")
                            value = excel_cell(item, book, sheet)
                            if value != {"type": "blank", "value": None}:
                                cells[column] = value
                        target.add(current, cells, node.get("hidden") in {"1", "true"}, node.get("s"))
                    elif tag == "col":
                        target.structure("columns", dict(node.attrib))
                    elif tag == "mergeCell":
                        target.structure("merges", node.attrib["ref"])
                    else:
                        target.metadata["declared_dimension"] = node.get("ref")
                    clear_node(node)
            excel_tables(archive, sheet._worksheet_path, target)
    finally:
        book.close()


def excel_tables(archive, path, target):
    path = PurePosixPath(path)
    rels = str(path.parent / "_rels" / (path.name + ".rels"))
    if rels not in archive.namelist():
        return
    root = etree.fromstring(archive.read(rels), parser=etree.XMLParser(**XML_OPTIONS))
    for relation in root:
        if not relation.get("Type", "").endswith("/table"):
            continue
        uri = relation.attrib["Target"]
        member = uri.lstrip("/") if uri.startswith("/") else str(path.parent / uri)
        # Standard worksheet table relationships use ../tables or an absolute package URI.
        member = normpath(member)
        if not member.startswith("xl/tables/") or archive.getinfo(member).file_size > 256 * 1024:
            raise SpreadsheetError("Unsupported worksheet table part.")
        table = etree.fromstring(archive.read(member), parser=etree.XMLParser(**XML_OPTIONS))
        target.structure("tables", {"range": table.attrib["ref"], "name": table.get("displayName"),
                                    "headers": [node.get("name") for node in table.iter(OOXML + "tableColumn")],
                                    "header_rows": int(table.get("headerRowCount", 1)),
                                    "totals_rows": int(table.get("totalsRowCount", 0))})


def delimited(content, kind, dataset, check, delimiter):
    text = content.decode("utf-8-sig")
    if "\x00" in text:
        raise SpreadsheetError("Delimited files must be UTF-8 text.")
    if not delimiter:
        try:
            delimiter = "\t" if kind == "tsv" else csv.Sniffer().sniff(text[:16384], delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","
    target = dataset.sheet("Table", "visible")
    target.metadata["delimiter"] = delimiter
    for row_number, values in enumerate(csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True), 1):
        if not row_number % 256:
            check()
        cells = {}
        for col, value in enumerate(values, 1):
            if value:
                cells[col] = cell("text", value)
        target.add(row_number, cells)


def legacy_xls(content, dataset, check):
    book = xlrd.open_workbook(file_contents=content, formatting_info=True, on_demand=True, ragged_rows=True)
    try:
        for index, name in enumerate(book.sheet_names()):
            sh = book.sheet_by_index(index)
            target = dataset.sheet(name, ("visible", "hidden", "veryHidden")[sh.visibility])
            target.metadata["limitations"] = ["Legacy XLS exposes stored values only. Formula expressions and cache freshness are unavailable."]
            for first, last, start, end in sh.merged_cells:
                target.structure("merges", f"{get_column_letter(start + 1)}{first + 1}:{get_column_letter(end)}{last}")
            for col, info in sh.colinfo_map.items():
                target.structure("columns", {"min": col + 1, "max": col + 1, "hidden": bool(info.hidden),
                                             "width": info.width, "style": info.xf_index})
            for row in range(sh.nrows):
                if not row % 256:
                    check()
                cells = {}
                for col in range(sh.row_len(row)):
                    source = sh.cell(row, col)
                    tag, value = source.ctype, source.value
                    if tag == xlrd.XL_CELL_EMPTY:
                        continue
                    style = sh.cell_xf_index(row, col)
                    fmt = book.format_map.get(book.xf_list[style].format_key)
                    extra = dict(style=style, number_format=fmt.format_str if fmt else None)
                    if tag == xlrd.XL_CELL_DATE:
                        cells[col + 1] = cell("datetime", xlrd.xldate_as_datetime(value, book.datemode).isoformat(), **extra)
                    elif tag == xlrd.XL_CELL_NUMBER:
                        cells[col + 1] = cell("number", number(str(value)), **extra)
                    elif tag == xlrd.XL_CELL_BOOLEAN:
                        cells[col + 1] = cell("boolean", bool(value), **extra)
                    elif tag == xlrd.XL_CELL_ERROR:
                        cells[col + 1] = cell("error", xlrd.error_text_from_code.get(value, "#ERROR"), **extra)
                    else:
                        cells[col + 1] = cell("blank" if tag == xlrd.XL_CELL_BLANK else "text", value or None, **extra)
                info = sh.rowinfo_map.get(row)
                target.add(row + 1, cells, bool(info and info.hidden), info.xf_index if info and info.has_default_xf_index else None)
            book.unload_sheet(index)
    finally:
        book.release_resources()


def ods_cell(node, styles):
    tag = node.get(OFFICE + "value-type")
    formula = node.get(TABLE + "formula")
    style = node.get(TABLE + "style-name")
    extra = {"style": style, "number_format": styles.get(style)} if style else {}
    if formula:
        if len(formula) > MAX_CELL_CHARS:
            raise SpreadsheetLimit("Spreadsheet formula exceeds the cell size limit.")
        extra.update(formula=formula, formula_status="cached_unverified" if tag else "uncached")
    if tag in {"float", "currency", "percentage"}:
        currency = node.get(OFFICE + "currency")
        return cell("number", number(node.attrib[OFFICE + "value"]),
                    **({"currency": currency} if currency else {}), **extra)
    if tag == "date":
        return cell("datetime", datetime.fromisoformat(node.attrib[OFFICE + "date-value"]).isoformat(), **extra)
    if tag == "time":
        return cell("duration", node.attrib[OFFICE + "time-value"], **extra)
    if tag == "boolean":
        return cell("boolean", node.attrib[OFFICE + "boolean-value"] == "true", **extra)
    if tag == "error":
        return cell("error", node.get(OFFICE + "string-value", "#ERROR"), **extra)
    if tag not in {None, "void", "string"}:
        raise SpreadsheetError("Unsupported OpenDocument cell type.")
    value = node.get(OFFICE + "string-value")
    if value is None:
        value = ods_text(node)
    return cell("text", value, **extra) if value or tag == "string" else cell("blank", **extra)


def ods_text(node):
    segments, length = [], 0

    def append(text):
        nonlocal length
        if text:
            length += len(text)
            if length > MAX_CELL_CHARS:
                raise SpreadsheetLimit("Spreadsheet contains a cell longer than 32,767 characters.")
            segments.append(text)

    def visit(part):
        if part.tag == TEXT + "s":
            append(" " * repeat(part, TEXT + "c", MAX_CELL_CHARS))
        elif part.tag == TEXT + "tab":
            append("\t")
        elif part.tag == TEXT + "line-break":
            append("\n")
        else:
            append(part.text)
            for child in part:
                visit(child)
                append(child.tail)

    for index, paragraph in enumerate(node.iterchildren(TEXT + "p")):
        if index:
            append("\n")
        visit(paragraph)
    return "".join(segments)


def repeat(node, attribute, limit=1_048_576):
    value = int(node.get(attribute, "1"))
    if not 1 <= value <= limit:
        raise SpreadsheetLimit("Spreadsheet repetition exceeds the coordinate limit.")
    return value


def ods(archive, dataset, check):
    # content.xml is parsed row by row. Column and worksheet styles can appear
    # before the data in either styles.xml or content.xml.
    styles, formats, visibility = {}, {}, {}
    if "styles.xml" in archive.namelist():
        with archive.open("styles.xml") as source:
            for node in trimmed_xml(source, check):
                ods_style(node, styles, formats, visibility)
    with archive.open("content.xml") as source:
        target = None
        row_number = column_number = 0
        for index, (event, node) in enumerate(etree.iterparse(source, events=("start", "end"), **XML_OPTIONS)):
            if not index % 1024:
                check()
            if event == "start":
                if node.tag == TABLE + "table":
                    if target is not None or not node.getparent().tag == OFFICE + "spreadsheet":
                        raise SpreadsheetError("Nested or non-worksheet OpenDocument tables are unsupported.")
                    style = node.get(TABLE + "style-name")
                    target = dataset.sheet(node.attrib[TABLE + "name"], visibility.get(style, "visible"))
                    row_number = column_number = 0
                continue
            if target is None:
                ods_style(node, styles, formats, visibility)
                clear_node(node)
            elif node.tag == TABLE + "table-column":
                count = repeat(node, TABLE + "number-columns-repeated", 16_384)
                target.structure("columns", {"min": column_number + 1, "max": column_number + count,
                                             "hidden": node.get(TABLE + "visibility", "visible") != "visible",
                                             "style": node.get(TABLE + "style-name")})
                column_number += count
                clear_node(node)
            elif node.tag == TABLE + "table-row":
                count = repeat(node, TABLE + "number-rows-repeated")
                row_number = ods_row(node, target, row_number, count, styles, check)
                clear_node(node)
            elif node.tag == TABLE + "table":
                clear_node(node)
                target = None


def ods_style(node, styles, formats, visibility):
    name = node.get(STYLE + "name")
    if node.tag.startswith(NUMBER) and name:
        formats[name] = node.tag.removeprefix(NUMBER)
    if node.tag == STYLE + "table-properties" and node.get(TABLE + "display") == "false":
        visibility[node.getparent().get(STYLE + "name")] = "hidden"
    if node.tag == STYLE + "style" and name:
        format_name = node.get(STYLE + "data-style-name")
        if format_name:
            styles[name] = formats.get(format_name, format_name)


def ods_row(node, target, row_number, count, styles, check):
    cells, merges = {}, []
    column = 1
    for item in node:
        if item.tag not in {TABLE + "table-cell", TABLE + "covered-table-cell"}:
            continue
        width = repeat(item, TABLE + "number-columns-repeated", 16_384)
        value = ods_cell(item, styles)
        if value != {"type": "blank", "value": None}:
            if column + width - 1 > MAX_COLUMNS:
                raise SpreadsheetLimit("Populated columns exceed column 512.")
            cells.update(dict.fromkeys(range(column, column + width), value))
        height = repeat(item, TABLE + "number-rows-spanned")
        span = repeat(item, TABLE + "number-columns-spanned", 16_384)
        if height > 1 or span > 1:
            if width > 1 or count > 1 or column + span - 1 > 16_384:
                raise SpreadsheetError("Unsupported repeated or out-of-range OpenDocument merge.")
            merges.append(f"{get_column_letter(column)}{row_number + 1}:{get_column_letter(column + span - 1)}{row_number + height}")
        column += width
    for span in merges:
        target.structure("merges", span)
    hidden = node.get(TABLE + "visibility", "visible") != "visible"
    style = node.get(TABLE + "style-name")
    if cells or hidden or style:
        if row_number + count > MAX_ROWS:
            raise SpreadsheetLimit("Populated or styled rows exceed row 120,000.")
        for index in range(row_number + 1, row_number + count + 1):
            if not index % 256:
                check()
            target.add(index, cells, hidden, style)
    return row_number + count


def load_dataset(kind, content, dataset, check, delimiter=None):
    """Fill the workset before it is exposed to clients."""
    try:
        if kind in {"csv", "tsv"}:
            delimited(content, kind, dataset, check, delimiter)
        elif kind == "xls":
            legacy_xls(content, dataset, check)
        else:
            with ZipFile(BytesIO(content)) as archive:
                validate_zip(archive, kind, check)
                if kind == "ods":
                    ods(archive, dataset, check)
                else:
                    excel(archive, content, dataset, check)
    except SpreadsheetError:
        raise
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, ArithmeticError, csv.Error,
            NotImplementedError, etree.LxmlError, xlrd.XLRDError, BadZipFile, InvalidFileException,
            StructError, CompressionError):
        raise SpreadsheetError("The spreadsheet is malformed or uses unsupported features.") from None
    if not dataset.sheets:
        raise SpreadsheetError("The workbook contains no readable worksheets.")
