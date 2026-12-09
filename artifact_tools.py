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


class Visual(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["photo", "diagram", "chart"]
    title: Title
    image: Annotated[int, Field(ge=0, le=31, description="1-based attached image number for a photo, otherwise 0.")]
    labels: Annotated[list[Title], Field(max_length=6, description="Short diagram stages or chart categories.")]
    values: Annotated[list[float], Field(max_length=6, description="Numeric values for a chart. Empty for photos and diagrams.")]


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
    visuals: Annotated[list[Visual], Field(max_length=2)] = Field(default_factory=list)


class Document(Arguments):
    sections: Annotated[list[Section], Field(min_length=1, max_length=24)]
    sources: Annotated[list[Text], Field(max_length=12)] = Field(default_factory=list)


class Tabular(Arguments):
    headers: Row
    rows: Rows


class Formula(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cell: Annotated[str, Field(pattern=r"^[A-J](?:[2-9]|[1-9][0-9]|10[01])$")]
    function: Literal["SUM", "AVERAGE", "MIN", "MAX", "COUNT", "PRODUCT"]
    range: Annotated[str, Field(pattern=r"^[A-J][1-9][0-9]{0,2}:[A-J][1-9][0-9]{0,2}$")]
    source_sheet: Annotated[str, Field(max_length=31)] = ""


class Worksheet(Tabular):
    formulas: Annotated[list[Formula], Field(max_length=12)]
    formats: Annotated[list[Literal["general", "currency_eur", "currency_usd", "percent", "decimal"]], Field(max_length=10)] = Field(default_factory=list)
    chart_column: Annotated[int, Field(ge=0, le=10, description="1-based numeric value column for a bar chart. 0 omits the chart.")] = 0
    chart_rows: Annotated[int, Field(ge=0, le=100, description="Leading data rows to chart, excluding subtotals. 0 charts all rows.")] = 0
    highlight_column: Annotated[int, Field(ge=0, le=10, description="1-based numeric column to highlight with a color scale. 0 omits highlighting.")] = 0


class Spreadsheet(Worksheet):
    worksheets: Annotated[list[Worksheet], Field(max_length=5)] = Field(default_factory=list)


class Slide(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    heading: Title
    bullets: Annotated[list[Annotated[str, Field(max_length=220)]], Field(max_length=6)]
    notes: Text = ""
    table: Annotated[list[Row], Field(max_length=6)] = Field(default_factory=list)
    visuals: Annotated[list[Visual], Field(max_length=1)] = Field(default_factory=list)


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


def visual_bytes(spec, images):
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    if spec.kind == "photo":
        if not 1 <= spec.image <= len(images):
            return None
        try:
            with Image.open(io.BytesIO(images[spec.image - 1])) as source:
                if source.width * source.height > 16_000_000 or source.format not in {"JPEG", "PNG", "GIF", "WEBP"}:
                    return None
                picture = ImageOps.exif_transpose(source).convert("RGB")
                picture.thumbnail((900, 600))
                out = io.BytesIO()
                picture.save(out, format="JPEG", quality=80)
                return out.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError):
            return None
    if not spec.labels:
        return None
    if spec.kind == "chart":
        if len(spec.labels) != len(spec.values) or any(not -1e9 <= n <= 1e9 for n in spec.values):
            return None
        out = io.BytesIO()
        chart(spec, out)
        return out.getvalue()
    out = io.BytesIO()
    diagram = Image.new("RGB", (900, 74 + 64 * len(spec.labels)), "#F1F5F9")
    draw = ImageDraw.Draw(diagram)
    font = ImageFont.truetype(str(fonts() / "Vera.ttf"), 17)
    draw.text((26, 19), spec.title[:65], font=font, fill="#17365D")
    for index, label in enumerate(spec.labels):
        y = 55 + 64 * index
        draw.rounded_rectangle((36, y, 860, y + 44), radius=9, fill="#17365D")
        draw.text((56, y + 11), f"{index + 1}. {label[:85]}", font=font, fill="white")
        if index + 1 < len(spec.labels):
            draw.line((72, y + 44, 72, y + 64), fill="#28719C", width=4)
    diagram.save(out, format="PNG")
    return out.getvalue()


def pdf(document, out, picture):
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Image, LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer
    from PIL import Image as PillowImage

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
        for visual in section.visuals:
            if raw := picture(visual):
                with PillowImage.open(io.BytesIO(raw)) as dimensions:
                    ratio = min(420 / dimensions.width, 245 / dimensions.height)
                    story.append(Image(io.BytesIO(raw), width=dimensions.width * ratio, height=dimensions.height * ratio))
                story.append(paragraph(visual.title, table_text))
        if section.table:
            check_rows(section.table, len(section.table[0]))
            cells = [[paragraph(value, table_text) for value in row] for row in section.table]
            story.extend([LongTable(cells, colWidths=[430 / len(cells[0])] * len(cells[0]), repeatRows=1,
                                    style=[("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E2E8F0")),
                                           ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                           ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#CBD5E1"))]),
                          Spacer(1, 10)])

    if document.sources:
        story.append(paragraph("Sources", heading))
        story.extend(paragraph(source, normal) for source in document.sources)

    def footer(canvas, _):
        canvas.setFont("ResoltyVera", 9)
        canvas.drawRightString(canvas._pagesize[0] - 66, 34, str(canvas.getPageNumber()))

    SimpleDocTemplate(out, title=document.title, author="Resolty").build(story, onFirstPage=footer, onLaterPages=footer)


def docx(document, out, picture):
    from docx import Document as WordDocument
    from docx.oxml import OxmlElement
    from docx.shared import Inches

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
        for visual in section.visuals:
            if raw := picture(visual):
                file.add_picture(io.BytesIO(raw), width=Inches(4.6))
                file.paragraphs[-1].paragraph_format.keep_with_next = True
                file.add_paragraph(visual.title, style="Caption")
        if section.table:
            check_rows(section.table, len(section.table[0]))
            table = file.add_table(rows=0, cols=len(section.table[0]), style="Light Shading Accent 1")
            for index, row in enumerate(section.table):
                table_row = table.add_row()
                if index == 0:
                    table_row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
                for cell, value in zip(table_row.cells, row):
                    cell.text = value
    if document.sources:
        file.add_heading("Sources", 1)
        for source in document.sources:
            file.add_paragraph(source)
    file.save(out)


def check_rows(rows, width):
    if any(len(row) != width for row in rows):
        raise ArtifactError("All rows must match the column count.")


def xlsx(document, out, citations=None):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.formatting.rule import ColorScaleRule
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils.cell import get_column_letter, range_boundaries
    from openpyxl.utils import quote_sheetname

    file = Workbook()
    file.properties.title = document.title
    file.remove(file.active)
    inputs = {"Data": document}
    for spec in document.worksheets:
        if not re.fullmatch(r"[\w][\w .-]{0,30}", spec.title) or spec.title.casefold() in {key.casefold() for key in inputs}:
            raise ArtifactError("Worksheet names must be distinct and contain ordinary letters, numbers or spaces.")
        inputs[spec.title] = spec
    number_formats = {"general": "General", "currency_eur": '"€"#,##0.00', "currency_usd": '"$"#,##0.00',
                      "percent": "0.00%", "decimal": "#,##0.00"}
    targets = {name: {formula.cell for formula in spec.formulas} for name, spec in inputs.items()}
    for name, spec in inputs.items():
        check_rows(spec.rows, len(spec.headers))
        if (len(targets[name]) != len(spec.formulas) or spec.chart_rows > len(spec.rows)
                or max(spec.chart_column, spec.highlight_column, len(spec.formats)) > len(spec.headers)):
            raise ArtifactError("Invalid worksheet column or duplicate formula target.")
        sheet = file.create_sheet(name)
        sheet.freeze_panes = "A2"
        for row_index, row in enumerate([spec.headers, *spec.rows], start=1):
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
                elif col <= len(spec.formats):
                    cell.number_format = number_formats[spec.formats[col - 1]]
                sheet.column_dimensions[get_column_letter(col)].width = 24
        sheet.auto_filter.ref = sheet.dimensions
        if spec.chart_column:
            plot = BarChart()
            plot.title = spec.headers[spec.chart_column - 1]
            plot.legend = None
            last_chart_row = (spec.chart_rows or len(spec.rows)) + 1
            plot.add_data(Reference(sheet, min_col=spec.chart_column, min_row=1, max_row=last_chart_row), titles_from_data=True)
            plot.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=last_chart_row))
            sheet.add_chart(plot, get_column_letter(len(spec.headers) + 2) + "2")
        if spec.highlight_column:
            col = get_column_letter(spec.highlight_column)
            sheet.conditional_formatting.add(f"{col}2:{col}{len(spec.rows) + 1}", ColorScaleRule(
                start_type="min", start_color="E2E8F0", end_type="max", end_color="5EEAD4"))

    for name, spec in inputs.items():
        for formula in spec.formulas:
            source_name = formula.source_sheet or name
            if source_name not in inputs:
                raise ArtifactError("Formula source worksheet does not exist.")
            source = inputs[source_name]
            target = file[name][formula.cell]
            left, top, right, bottom = range_boundaries(formula.range)
            if (not 1 <= left <= right <= len(source.headers) or not 2 <= top <= bottom <= len(source.rows) + 1
                    or target.column > len(spec.headers) or target.row > len(spec.rows) + 1 or target.value not in (None, "")
                    or any(cell.coordinate in targets[source_name] for row in file[source_name][formula.range] for cell in row)):
                raise ArtifactError("Use an empty target and reference populated data rows only.")
            ref = f"{quote_sheetname(source_name)}!" if source_name != name else ""
            target.value = f"={formula.function}({ref}{formula.range})"
    if citations:
        sheet = file.create_sheet("Research sources")
        sheet.freeze_panes = "A2"
        sheet.append(("Source", "URL", "Publication date"))
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(fill_type="solid", fgColor="17365D")
        for row, item in enumerate(citations, 2):
            for col, value in enumerate((item["title"] or "Source", item["url"], item["published_date"] or ""), 1):
                cell = sheet.cell(row, col, value)
                cell.data_type = "s"
            sheet.cell(row, 2).hyperlink = item["url"]
            sheet.cell(row, 2).style = "Hyperlink"
        for col, width in zip("ABC", (40, 65, 20)):
            sheet.column_dimensions[col].width = width
    file.save(out)


def csv_file(document, out):
    check_rows(document.rows, len(document.headers))
    content = io.StringIO(newline="")
    writer = csv.writer(content)
    for row in [document.headers, *document.rows]:
        writer.writerow(["'" + cell if cell.lstrip().startswith(("=", "+", "-", "@")) or cell.startswith(("\t", "\r", "\n"))
                         else cell for cell in row])
    out.write(content.getvalue().encode("utf-8-sig"))


def pptx(document, out, picture, citations=None):
    from PIL import Image
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR
    from pptx import Presentation as PowerPoint
    from pptx.util import Inches, Pt

    file = PowerPoint()
    file.slide_width, file.slide_height = Inches(13.333), Inches(7.5)
    file.core_properties.title = document.title
    slide = file.slides.add_slide(file.slide_layouts[6])
    slide.background.fill.solid()
    slide.background.fill.fore_color.rgb = RGBColor.from_string("17365D")
    bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(.9), Inches(2.26), Inches(.9), Inches(.075))
    bar.fill.solid()
    bar.fill.fore_color.rgb = RGBColor.from_string("67D3CD")
    bar.line.fill.background()
    title_box = slide.shapes.add_textbox(Inches(.85), Inches(2.5), Inches(11.45), Inches(2.7)).text_frame
    title_box.word_wrap = True
    title_box.vertical_anchor = MSO_ANCHOR.TOP
    cover_title = title_box.paragraphs[0]
    cover_title.text = document.title
    cover_title.font.size = Pt(37 if len(document.title) > 70 else 46)
    cover_title.font.bold = True
    cover_title.font.color.rgb = RGBColor.from_string("FFFFFF")
    for part in document.slides:
        slide = file.slides.add_slide(file.slide_layouts[1])
        slide.shapes.title.text = part.heading
        slide.shapes.title.width = Inches(11.9)
        slide.shapes.title.text_frame.paragraphs[0].font.size = Pt(33)
        accent = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(.5), Inches(1.57), Inches(12.3), Inches(.045))
        accent.fill.solid()
        accent.fill.fore_color.rgb = RGBColor.from_string("28719C")
        accent.line.fill.background()
        placeholder = slide.placeholders[1]
        placeholder.top, placeholder.left, placeholder.height = Inches(1.85), Inches(.62), Inches(4.85)
        raw = picture(part.visuals[0]) if part.visuals else None
        placeholder.width = Inches(5.6 if raw else 11.8)
        if part.table:
            check_rows(part.table, len(part.table[0]))
            placeholder.height = Inches(2.4)
            table = slide.shapes.add_table(len(part.table), len(part.table[0]), Inches(.7), Inches(4.45),
                                           Inches(5.4 if raw else 11.5), Inches(2.35)).table
            for row, values in enumerate(part.table):
                for col, value in enumerate(values):
                    cell = table.cell(row, col)
                    cell.text = value
                    cell.text_frame.paragraphs[0].font.size = Pt(12)
        body = placeholder.text_frame
        body.word_wrap = True
        for index, value in enumerate(part.bullets):
            item = body.add_paragraph() if index else body.paragraphs[0]
            item.text = value
            item.font.size = Pt(18 if len(part.bullets) > 4 or part.table else 22)
            item.space_after = Pt(10)
        if raw:
            with Image.open(io.BytesIO(raw)) as dimensions:
                ratio = min(6.1 / dimensions.width, 4.65 / dimensions.height)
                width, height = dimensions.width * ratio, dimensions.height * ratio
                slide.shapes.add_picture(io.BytesIO(raw), Inches(6.45), Inches(1.85 + (4.65 - height) / 2), Inches(width), Inches(height))
        if part.notes:
            slide.notes_slide.notes_text_frame.text = part.notes
    if citations:
        slide = file.slides.add_slide(file.slide_layouts[1])
        slide.shapes.title.text = "Research sources"
        body = slide.placeholders[1].text_frame
        for index, item in enumerate(citations):
            paragraph = body.add_paragraph() if index else body.paragraphs[0]
            link = paragraph.add_run()
            link.text = (item["title"] or f"Source {index + 1}")[:100]
            link.font.size = Pt(19)
            link.hyperlink.address = item["url"]
        slide.notes_slide.notes_text_frame.text = "\n".join(item["url"] for item in citations)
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
        result = {key: ({prop: flatten(item) for prop, item in child.items()} if key == "properties" else flatten(child))
                  for key, child in value.items() if key in {"type", "properties", "required", "items", "enum", "additionalProperties", "description"}}
        if "properties" in result:
            result["required"] = list(result["properties"])
        return result

    return {"name": name, "description": "Create the requested downloadable file from complete structured content. Use real attached images by number. "
            "Use a diagram with labels or a chart with verified data when helpful. Never write image placeholders. "
            "Use empty optional text or lists where unused; do not make up photos, sources or chart values.",
            "parameters": flatten(schema)}


def render(name, arguments, images=(), citations=None):
    schema, renderer, extension, mime = TOOLS[name]
    if not isinstance(arguments, str) or len(arguments.encode("utf-8")) > MAX_ARGUMENTS:
        raise ArtifactError("The document content exceeds the tool limit.")
    try:
        data = schema.model_validate_json(arguments)
        if citations is not None:
            if not isinstance(data, (Document, Presentation, Spreadsheet)) or not citations:
                raise ArtifactError("A research document requires verified sources.")
            if isinstance(data, Document):
                # Source lines come from Router-normalized provider evidence.
                data.sources = [f"{item['title'] or 'Source'} — {item['url']}" +
                                (f" ({item['published_date']})" if item.get("published_date") else "") for item in citations]
        values = [data.model_dump()]
        source_urls = {item["url"] for item in citations} if citations else set()
        while values:
            value = values.pop()
            if isinstance(value, dict):
                values.extend(value.values())
            elif isinstance(value, list):
                values.extend(value)
            elif isinstance(value, str) and re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value):
                raise ArtifactError("The document contains unsupported control characters.")
            elif citations is not None and isinstance(value, str):
                links = re.findall(r"https?://[^\s<>\x22']+", value)
                if any(link not in source_urls and link.rstrip(".,;:)]}") not in source_urls for link in links):
                    raise ArtifactError("The research document contains a URL outside its verified sources.")
        out = io.BytesIO()
        missing_visuals = 0
        embedded_visuals = 0

        def picture(spec):
            nonlocal embedded_visuals, missing_visuals
            content = visual_bytes(spec, images)
            if content:
                embedded_visuals += 1
            else:
                missing_visuals += 1
            return content

        if renderer is pptx:
            renderer(data, out, picture, citations)
        elif renderer is xlsx:
            renderer(data, out, citations)
        elif renderer in (pdf, docx):
            renderer(data, out, picture)
        else:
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
            "base64": base64.b64encode(raw).decode("ascii"), "source": data.model_dump_json(exclude_defaults=True),
            "embedded_visuals": embedded_visuals, "missing_visuals": missing_visuals}
