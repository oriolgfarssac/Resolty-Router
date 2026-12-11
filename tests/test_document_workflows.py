from base64 import b64decode, b64encode
from io import BytesIO

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from test_gateway import AUTH, client, settings as settings


def no_remote(_):
    pytest.fail("Document operations must not call a model or network service")


def fixture_pdf(last_scanned=False):
    result = BytesIO()
    pdf = Canvas(result)
    for page in range(1, 21):
        if last_scanned and page == 20:
            image = Image.new("RGB", (240, 160), "red")
            pdf.drawImage(ImageReader(image), 40, 350)
        else:
            for index in range(36):
                pdf.drawString(40, 750 - index * 16, f"Technical operating instructions, page {page}, section {index + 1}.")
            if page == 20:
                pdf.drawString(32, 120, "Cancellation notice: 47 days")
                pdf.drawString(320, 120, "Settlement balance: 317.28")
        pdf.showPage()
    pdf.save()
    return result.getvalue()


def fixture_word():
    document = Document()
    document.add_heading("Quarterly agreement", level=1)
    document.sections[0].header.paragraphs[0].text = "Contract header 42"
    for index in range(210):
        document.add_paragraph(f"Opening policy framework and general administrative instructions {index}.")
    paragraph = document.add_paragraph()
    paragraph.add_run("Preserve formatting. ").italic = True
    paragraph.add_run("Replace budget label").bold = True
    row = document.add_table(rows=1, cols=2).rows[0]
    row.cells[0].text, row.cells[1].text = "Final section fee", "317.28"
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def fixture_slides():
    deck = Presentation()
    for index in range(15):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(2)).text_frame
        run = box.paragraphs[0].add_run()
        run.text = ("Regular charter operations " * 120) if index != 14 else "Replace budget label"
        run.font.bold = True
    slide.notes_slide.notes_text_frame.text = "Final speaker note: prepare 47 invoices."
    table = slide.shapes.add_table(1, 2, Inches(1), Inches(3), Inches(7), Inches(1)).table
    table.cell(0, 0).text, table.cell(0, 1).text = "Balance", "317.28"
    data = CategoryChartData()
    data.categories = ("January", "February")
    data.add_series("Revenue", (35, 83))
    slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(4), Inches(5), Inches(2), data)
    output = BytesIO()
    deck.save(output)
    return output.getvalue()


def fixture_xlsx():
    workbook = Workbook()
    sh = workbook.active
    sh.title = "Sales"
    sh["A1"], sh["A2"], sh["B1"] = 20, -50, "=SUM(A1:A2)"
    sh["A1"].number_format = '"€"#,##0.00'
    workbook.create_sheet("Other")["A1"] = "untouched"
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def send(api, route, kind, body, **extra):
    return api.post("/v1/attachments/" + route, headers=AUTH,
                    json={"format": kind, "base64": b64encode(body).decode(), **extra})


def get_data(response):
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    return response.json()["data"]


def test_full_scan_and_explicit_sources_beyond_office_previews(settings):
    pdf, word, deck = fixture_pdf(), fixture_word(), fixture_slides()
    with client(settings, no_remote) as api:
        for kind, body, question, target in [
            ("pdf", pdf, "What is the cancellation notice on the final page?", "Cancellation notice: 47 days"),
            ("docx", word, "What fee does the agreement specify?", "317.28"),
            ("pptx", deck, "What are the notes and numbers on the final slide?", "prepare 47 invoices"),
        ]:
            result = get_data(send(api, "inspect", kind, body, view={"query": question, "max_bytes": 6_000}))
            assert target in str(result["items"])
            assert result["coverage"]["records_scanned"] >= result["coverage"]["records_returned"]
            if kind == "docx":
                assert result["coverage"]["selection"] == "selected"
                assert result["coverage"]["records_scanned"] == 214
                earlier = get_data(send(api, "inspect", kind, word))
                assert "317.28" not in repr(earlier["items"])
            else:
                assert result["coverage"]["selection"] == "part"
                assert result["coverage"]["part"] == (20 if kind == "pdf" else 15)
                assert "317.28" in str(result["items"])
        slide = get_data(send(api, "inspect", "pptx", deck, view={"part": 15, "max_bytes": 8_000}))
        assert any(item.get("category") == "February" and item["value"] in ("83", "83.0") for item in slide["items"])
        scan = get_data(send(api, "inspect", "pdf", fixture_pdf(last_scanned=True),
                             view={"part": 20, "max_bytes": 1_024}))
        assert scan["coverage"]["unreadable_units"] == [20] and scan["coverage"]["visual_units"] == [20]
        assert send(api, "inspect", "pdf", pdf, view={"part": 21, "max_bytes": 1_024}).status_code == 422


@pytest.mark.parametrize(("fmt", "builder", "op"), [
    ("pdf", fixture_pdf, {"op": "select_pages", "pages": [20, 1]}),
    ("docx", fixture_word, {"op": "replace_text", "find": "Replace budget label", "replace": "Updated June budget"}),
    ("pptx", fixture_slides, {"op": "replace_text", "find": "Replace budget label", "replace": "Updated June budget", "slide": 15}),
    ("xlsx", fixture_xlsx, {"op": "scale_range", "sheet": "Sales", "range": "A1:A2", "factor": "1.1"}),
])
def test_targeted_document_edits_reopen_and_preserve_unrelated_content(settings, fmt, builder, op):
    content = builder()
    with client(settings, no_remote) as api:
        assert api.post("/v1/attachments/transform", json={}).status_code == 401
        result = get_data(send(api, "transform", fmt, content, operation=op))
    raw = b64decode(result["artifact"]["base64"])
    assert raw != content and result["artifact"]["name"] == "edited-document." + fmt
    edited = BytesIO(raw)
    if fmt == "pdf":
        pdf = PdfReader(edited)
        assert len(pdf.pages) == 2 and "47 days" in pdf.pages[0].extract_text() and "page 1" in pdf.pages[1].extract_text()
    elif fmt == "docx":
        doc = Document(edited)
        assert doc.paragraphs[-1].runs[-1].text == "Updated June budget" and doc.paragraphs[-1].runs[-1].bold
        assert doc.paragraphs[-1].runs[0].italic and doc.tables[0].cell(0, 1).text == "317.28"
    elif fmt == "pptx":
        ppt = Presentation(edited)
        assert len(ppt.slides) == 15 and ppt.slides[0].shapes[0].text.startswith("Regular charter")
        run = ppt.slides[14].shapes[0].text_frame.paragraphs[0].runs[0]
        assert run.text == "Updated June budget" and run.font.bold
        assert ppt.slides[14].shapes[2].chart.series[0].values == (35.0, 83.0)
    else:
        book = load_workbook(edited)
        assert [book["Sales"][cell].value for cell in ("A1", "A2", "B1")] == [22, -55, "=SUM(A1:A2)"]
        assert book["Sales"]["A1"].number_format == '"€"#,##0.00' and book["Other"]["A1"].value == "untouched"
        assert result["change"]["recalculate_on_open"]


def test_active_pdf_and_unverifiable_edits_are_rejected(settings):
    original = PdfReader(BytesIO(fixture_pdf()))
    writer = PdfWriter()
    writer.add_page(original.pages[0])
    writer.add_js("app.alert('must not run')")
    active = BytesIO()
    writer.write(active)
    with client(settings, no_remote) as api:
        assert send(api, "transform", "pdf", active.getvalue(),
                    operation={"op": "select_pages", "pages": [1]}).status_code == 422
        assert send(api, "transform", "xlsx", fixture_xlsx(),
                    operation={"op": "scale_range", "sheet": "Sales", "range": "A1:B2", "factor": "2"}).status_code == 422
        assert send(api, "transform", "docx", fixture_word(),
                    operation={"op": "replace_text", "find": "not present", "replace": "other"}).status_code == 422
