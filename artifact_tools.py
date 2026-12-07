import base64
import csv
import io
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from xml.sax.saxutils import escape
from zipfile import ZipFile

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_ARGUMENTS = 64 * 1024
MAX_ARTIFACT = 1024 * 1024
Title = Annotated[str, Field(min_length=1, max_length=120)]
Text = Annotated[str, Field(max_length=2800)]
Cell = Annotated[str, Field(max_length=180)]
Row = Annotated[list[Cell], Field(min_length=1, max_length=10)]
Rows = Annotated[list[Row], Field(max_length=100)]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: Title


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    heading: Title
    paragraphs: Annotated[list[Text], Field(max_length=8)]
    bullets: Annotated[list[Text], Field(max_length=12)]
    table: Annotated[list[Row], Field(max_length=20)]
    page_break: bool


class Document(Arguments):
    sections: Annotated[list[Section], Field(min_length=1, max_length=24)]


class Tabular(Arguments):
    headers: Row
    rows: Rows


class Formula(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cell: Annotated[str, Field(pattern=r"^[A-J](?:[2-9]|[1-9][0-9]|10[01])$")]
    function: Literal["SUM", "AVERAGE", "MIN", "MAX"]
    range: Annotated[str, Field(pattern=r"^[A-J][1-9][0-9]{0,2}:[A-J][1-9][0-9]{0,2}$")]


class Spreadsheet(Tabular):
    formulas: Annotated[list[Formula], Field(max_length=12)]


class Slide(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    heading: Title
    bullets: Annotated[list[Annotated[str, Field(max_length=220)]], Field(max_length=6)]


class Presentation(Arguments):
    slides: Annotated[list[Slide], Field(min_length=1, max_length=20)]


class Chart(Arguments):
    labels: Annotated[list[Annotated[str, Field(min_length=1, max_length=32)]], Field(min_length=1, max_length=12)]
    values: Annotated[list[Annotated[float, Field(ge=-1e9, le=1e9, allow_inf_nan=False)]], Field(min_length=1, max_length=12)]


class TextFile(Arguments):
    text: Annotated[str, Field(min_length=1, max_length=24000)]


class ArtifactError(ValueError):
    pass


@lru_cache(maxsize=2)
def fonts():
    import reportlab
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    directory = Path(reportlab.__file__).parent / "fonts"
    pdfmetrics.registerFont(TTFont("ResoltyVera", str(directory / "Vera.ttf")))
    pdfmetrics.registerFont(TTFont("ResoltyVeraBold", str(directory / "VeraBd.ttf")))
    return directory


def pdf(document, out):
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer

    fonts()
    normal = ParagraphStyle("Body", fontName="ResoltyVera", fontSize=10.5, leading=15, spaceAfter=8)
    title = ParagraphStyle("Title", parent=normal, fontName="ResoltyVeraBold", fontSize=20, leading=25, spaceAfter=18)
    heading = ParagraphStyle("Heading", parent=normal, fontName="ResoltyVeraBold", fontSize=14, leading=19, keepWithNext=True)
    table_text = ParagraphStyle("Cell", parent=normal, fontSize=8, leading=11, spaceAfter=0)

    def paragraph(value, style):
        return Paragraph(escape(value).replace("\n", "<br/>"), style)

    story = [paragraph(document.title, title)]
    for index, section in enumerate(document.sections):
        if index and section.page_break:
            story.append(PageBreak())
        story.append(paragraph(section.heading, heading))
        story.extend(paragraph(text, normal) for text in section.paragraphs)
        story.extend(paragraph("• " + text, normal) for text in section.bullets)
        if section.table:
            check_rows(section.table, len(section.table[0]))
            cells = [[paragraph(value, table_text) for value in row] for row in section.table]
            story.extend([LongTable(cells, colWidths=[430 / len(cells[0])] * len(cells[0]), repeatRows=1,
                                    style=[("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E2E8F0")),
                                           ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                           ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#CBD5E1"))]),
                          Spacer(1, 10)])

    def footer(canvas, _):
        canvas.setFont("ResoltyVera", 9)
        canvas.drawRightString(canvas._pagesize[0] - 66, 34, str(canvas.getPageNumber()))

    SimpleDocTemplate(out, title=document.title, author="Resolty").build(story, onFirstPage=footer, onLaterPages=footer)


def docx(document, out):
    from docx import Document as WordDocument

    file = WordDocument()
    file.core_properties.title = document.title
    file.core_properties.author = "Resolty"
    file.add_heading(document.title, 0)
    for index, section in enumerate(document.sections):
        if index and section.page_break:
            file.add_page_break()
        file.add_heading(section.heading, 1)
        for text in section.paragraphs:
            file.add_paragraph(text)
        for text in section.bullets:
            file.add_paragraph(text, style="List Bullet")
        if section.table:
            check_rows(section.table, len(section.table[0]))
            table = file.add_table(rows=0, cols=len(section.table[0]), style="Light Shading Accent 1")
            for row in section.table:
                for cell, value in zip(table.add_row().cells, row):
                    cell.text = value
    file.save(out)


def check_rows(rows, width):
    if any(len(row) != width for row in rows):
        raise ArtifactError("All rows must match the column count.")


def xlsx(document, out):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils.cell import get_column_letter, range_boundaries

    check_rows(document.rows, len(document.headers))
    file = Workbook()
    sheet = file.active
    sheet.title = "Data"
    file.properties.title = document.title
    sheet.freeze_panes = "A2"
    for row_index, row in enumerate([document.headers, *document.rows], start=1):
        for col, value in enumerate(row, start=1):
            cell = sheet.cell(row_index, col)
            if row_index > 1 and re.fullmatch(r"-?\d{1,12}(?:\.\d{1,6})?", value) and not re.match(r"-?0\d", value):
                cell.value = float(value) if "." in value else int(value)
            else:
                cell.value = value
                cell.data_type = "s"
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if row_index == 1:
                cell.fill = PatternFill(fill_type="solid", fgColor="17365D")
                cell.font = Font(bold=True, color="FFFFFF")
            sheet.column_dimensions[get_column_letter(col)].width = 28
    targets = {formula.cell for formula in document.formulas}
    if len(targets) != len(document.formulas):
        raise ArtifactError("Formula target cells must be unique.")
    for formula in document.formulas:
        target = sheet[formula.cell]
        left, top, right, bottom = range_boundaries(formula.range)
        if (not 1 <= left <= right <= len(document.headers) or not 2 <= top <= bottom <= len(document.rows) + 1
                or target.column > len(document.headers) or target.row > len(document.rows) + 1
                or target.value not in (None, "") or any(cell.coordinate in targets for row in sheet[formula.range] for cell in row)):
            raise ArtifactError("Use an empty target and reference populated data rows only.")
        target.value = f"={formula.function}({formula.range})"
    sheet.auto_filter.ref = sheet.dimensions
    file.save(out)


def csv_file(document, out):
    check_rows(document.rows, len(document.headers))
    content = io.StringIO(newline="")
    writer = csv.writer(content)
    for row in [document.headers, *document.rows]:
        writer.writerow(["'" + cell if cell.lstrip().startswith(("=", "+", "-", "@")) or cell.startswith(("\t", "\r", "\n"))
                         else cell for cell in row])
    out.write(content.getvalue().encode("utf-8-sig"))


def pptx(document, out):
    from pptx import Presentation as PowerPoint
    from pptx.util import Pt

    file = PowerPoint()
    file.core_properties.title = document.title
    slide = file.slides.add_slide(file.slide_layouts[0])
    slide.shapes.title.text = document.title
    for part in document.slides:
        slide = file.slides.add_slide(file.slide_layouts[1])
        slide.shapes.title.text = part.heading
        body = slide.placeholders[1].text_frame
        body.word_wrap = True
        for index, value in enumerate(part.bullets):
            item = body.add_paragraph() if index else body.paragraphs[0]
            item.text = value
            item.font.size = Pt(19)
    file.save(out)


def chart(document, out):
    from PIL import Image, ImageDraw, ImageFont

    if len(document.labels) != len(document.values):
        raise ArtifactError("Chart labels and values must have the same length.")
    image = Image.new("RGB", (1100, 98 + 44 * len(document.labels)), "#F8FAFC")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(str(fonts() / "Vera.ttf"), 17)
    bold = ImageFont.truetype(str(fonts() / "VeraBd.ttf"), 23)
    draw.text((26, 22), document.title, font=bold, fill="#17365D")
    low, high = min(0, *document.values), max(1, *document.values)
    axis = 430 + round((0 - low) * 517 / (high - low))
    draw.line((axis, 64, axis, image.height - 18), fill="#64748B", width=2)
    for index, (label, value) in enumerate(zip(document.labels, document.values)):
        y = 69 + index * 44
        end = 430 + round((value - low) * 517 / (high - low))
        draw.text((26, y), label, font=font, fill="#0F172A")
        draw.rectangle((min(axis, end), y - 1, max(axis, end), y + 22), fill="#28719C")
        draw.text((960, y), f"{value:,.6g}", font=font, fill="#0F172A")
    image.save(out, format="PNG")


TOOLS = {
    "generate_pdf": (Document, pdf, "pdf", "application/pdf"),
    "generate_docx": (Document, docx, "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "generate_xlsx": (Spreadsheet, xlsx, "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "generate_pptx": (Presentation, pptx, "pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "generate_csv": (Tabular, csv_file, "csv", "text/csv"),
    "generate_chart": (Chart, chart, "png", "image/png"),
    "generate_text_file": (TextFile, lambda model, out: out.write(model.text.encode("utf-8")), "txt", "text/plain"),
}
ZIP_PART = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}


def tool_schema(name):
    schema = TOOLS[name][0].model_json_schema()
    definitions = schema.get("$defs", {})

    def flatten(value):
        if isinstance(value, list):
            return [flatten(item) for item in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            return flatten(definitions[value["$ref"].split("/")[-1]])
        return {key: ({prop: flatten(item) for prop, item in child.items()} if key == "properties" else flatten(child))
                for key, child in value.items() if key in {"type", "properties", "required", "items", "enum", "additionalProperties"}}

    return {"name": name, "description": "Create the requested downloadable file from complete structured content.",
            "parameters": flatten(schema)}


def render(name, arguments):
    schema, renderer, extension, mime = TOOLS[name]
    if not isinstance(arguments, str) or len(arguments.encode("utf-8")) > MAX_ARGUMENTS:
        raise ArtifactError("The document content exceeds the tool limit.")
    try:
        data = schema.model_validate_json(arguments)
        values = [data.model_dump()]
        while values:
            value = values.pop()
            if isinstance(value, dict):
                values.extend(value.values())
            elif isinstance(value, list):
                values.extend(value)
            elif isinstance(value, str) and re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value):
                raise ArtifactError("The document contains unsupported control characters.")
        out = io.BytesIO()
        renderer(data, out)
        raw = out.getvalue()
        if not 0 < len(raw) <= MAX_ARTIFACT:
            raise ArtifactError("The generated file exceeds the download limit.")
        if extension in ZIP_PART:
            with ZipFile(out) as archive:
                if ZIP_PART[extension] not in archive.namelist() or archive.testzip() is not None:
                    raise ArtifactError("The generated Office file failed validation.")
        if extension == "pdf" and not (raw.startswith(b"%PDF-") and raw.rstrip().endswith(b"%%EOF")):
            raise ArtifactError("The generated PDF failed validation.")
        if extension == "png":
            from PIL import Image
            with Image.open(out) as image:
                image.verify()
    except (ValidationError, UnicodeError) as exc:
        raise ArtifactError("The model returned invalid document content.") from exc
    slug = unicodedata.normalize("NFKD", data.title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")[:70].strip("-")
    return {"name": f"{slug or 'document'}.{extension}", "mime": mime, "size": len(raw),
            "base64": base64.b64encode(raw).decode("ascii")}
