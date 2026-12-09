from base64 import b64encode
from io import BytesIO
from zipfile import ZipFile

import pytest
from docx import Document
from openpyxl import Workbook
from pptx import Presentation

from artifact_tools import render
from protocol import encode
from test_gateway import AUTH, client, settings


@pytest.mark.parametrize("kind", ["docx", "xlsx", "pptx", "csv"])
def test_office_inspection_uses_local_parser(settings, kind):
    buffer = BytesIO()
    if kind == "docx":
        file = Document()
        file.add_paragraph("customer document")
    elif kind == "xlsx":
        file = Workbook()
        file.active["B1"] = "=SUM(A1:A5)"
    elif kind == "pptx":
        file = Presentation()
        file.slides.add_slide(file.slide_layouts[0]).shapes.title.text = "customer presentation"
    else:
        buffer.write(b'name,amount\n"customer, example",12\n')
    if kind != "csv":
        file.save(buffer)
    with client(settings, lambda _: pytest.fail("No network calls allowed")) as api:
        request = {"format": kind, "base64": b64encode(buffer.getvalue()).decode()}
        assert api.post("/v1/attachments/inspect", json=request).status_code == 401
        response = api.post("/v1/attachments/inspect", headers=AUTH, json=request)
        assert response.status_code == 200
        result = response.json()["data"]
        assert result["trust"] == "untrusted_document_content" and result["items"]
        if kind == "xlsx":
            assert result["items"][1]["value"] == "=SUM(A1:A5)" and result["items"][1]["formula"]
        elif kind == "csv":
            assert result["items"][1]["values"] == ["customer, example", "12"]


@pytest.mark.parametrize("part,value", [
    ("word/vbaProject.bin", b"macro"),
    ("../escape.xml", b"<test/>"),
    ("word/_rels/document.xml.rels", b'<Relationships><Relationship TargetMode="External"/></Relationships>'),
    ("word/custom.xml", b'<!DOCTYPE x [<!ENTITY z "test">]><x>&z;</x>'),
    ("word/large.dat", b"\x00" * (8 * 1024 * 1024)),
])
def test_malicious_office_archive_is_rejected(settings, part, value):
    from zipfile import ZIP_DEFLATED
    data = BytesIO()
    with ZipFile(data, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")
        archive.writestr(part, value)
    with client(settings, lambda _: pytest.fail("No network calls allowed")) as api:
        response = api.post("/v1/attachments/inspect", headers=AUTH,
                            json={"format": "docx", "base64": b64encode(data.getvalue()).decode()})
        assert response.status_code == 422
        assert response.json()["error"]["type"] == "invalid_office_file"


def test_limits_and_oversized_inline_office_input(settings):
    with client(settings, lambda _: pytest.fail("No network calls allowed")) as api:
        limits = api.get("/v1/attachments/limits", headers=AUTH).json()
        assert limits["chat_body_bytes"] == settings.max_body_bytes
        assert limits["office_inspection"]["file_bytes"] == 1024 * 1024
        response = api.post("/v1/attachments/inspect", headers=AUTH, json={"format": "csv", "base64": "x" * 1500000})
        assert response.status_code == 413


def test_generated_word_table_marks_the_repeated_header():
    from base64 import b64decode
    result = render("generate_docx", encode({"title": "Report", "sections": [{"heading": "Costs",
                    "paragraphs": [], "bullets": [], "page_break": False,
                    "table": [["Item", "Cost"], ["Example", "12"]]}]}))
    word = Document(BytesIO(b64decode(result["base64"])))
    assert word.tables[0].rows[0].cells[0].text == "Item"
    assert word.tables[0].rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert not word.tables[0].rows[1]._tr.xpath("./w:trPr/w:tblHeader")
