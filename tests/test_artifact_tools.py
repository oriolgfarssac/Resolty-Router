import csv
import io
import json
from base64 import b64decode

import pytest
from docx import Document
from openpyxl import load_workbook
from PIL import Image
from pptx import Presentation
from pypdf import PdfReader

from artifact_tools import ArtifactError, render, tool_schema


DOCUMENT = {"title": "Planificació", "sections": [
    {"heading": "Secció", "paragraphs": ["Hàbits, colaboración i l·l."], "bullets": ["Primera tasca"],
     "table": [["Nom", "Valor"], ["Mètrica", "12"]], "page_break": False},
    {"heading": "Següent", "paragraphs": ["Segundo capítulo"], "bullets": [], "table": [], "page_break": True},
]}
TABLE = {"title": "Dades", "headers": ["Nom", "Valor"], "rows": [["=WEBSERVICE(A1)", "12"], ["Total", ""]]}


def generate(tool, data):
    artifact = render(tool, json.dumps(data))
    raw = b64decode(artifact["base64"], validate=True)
    assert artifact["size"] == len(raw)
    return raw


def test_pdf_and_docx_open_with_unicode_tables_and_page_breaks():
    pdf = PdfReader(io.BytesIO(generate("generate_pdf", DOCUMENT)))
    assert len(pdf.pages) == 2
    assert "Hàbits, colaboración i l·l." in pdf.pages[0].extract_text()
    word = Document(io.BytesIO(generate("generate_docx", DOCUMENT)))
    assert word.paragraphs[0].text == "Planificació"
    assert word.tables[0].cell(1, 0).text == "Mètrica"


def test_xlsx_and_csv_block_untrusted_formulas_and_allow_bounded_numeric_formulas():
    raw = generate("generate_xlsx", {**TABLE, "formulas": [{"cell": "B3", "function": "SUM", "range": "B2:B2"}]})
    sheet = load_workbook(io.BytesIO(raw)).active
    assert sheet["A2"].data_type == "s" and sheet["B2"].value == 12
    assert sheet["B3"].value == "=SUM(B2:B2)" and sheet.freeze_panes == "A2"
    rows = list(csv.reader(io.StringIO(generate("generate_csv", TABLE).decode("utf-8-sig"))))
    assert rows[1] == ["'=WEBSERVICE(A1)", "12"]
    with pytest.raises(ArtifactError):
        generate("generate_xlsx", {**TABLE, "formulas": [{"cell": "B3", "function": "SUM", "range": "B2:B3"}]})


def test_presentation_chart_and_text_open_in_standard_formats():
    slides = Presentation(io.BytesIO(generate("generate_pptx", {"title": "Presentació",
                          "slides": [{"heading": "Exemple", "bullets": ["Un punt"]}]})))
    assert slides.slides[1].shapes.title.text == "Exemple"
    png = Image.open(io.BytesIO(generate("generate_chart", {"title": "Evolució", "labels": ["Gener", "Febrer"], "values": [-1, 9]})))
    assert png.format == "PNG" and png.width == 1100
    assert generate("generate_text_file", {"title": "../nota", "text": "Dilluns"}).decode() == "Dilluns"


def test_schemas_are_closed_and_malformed_data_fails():
    schema = tool_schema("generate_pdf")["parameters"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["sections"]["items"]["additionalProperties"] is False
    with pytest.raises(ArtifactError):
        generate("generate_pdf", {**DOCUMENT, "system_command": "test"})
    with pytest.raises(ArtifactError):
        generate("generate_text_file", {"title": "Text", "text": "\x00"})
