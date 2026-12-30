import asyncio
import io
import zipfile

import httpx
import pytest

import extraction
from test_gateway import AUTH, client, settings  # noqa: F401

PROJECT = "https://project.supabase.co"
SIGNED = PROJECT + "/storage/v1/object/sign/chat-attachments/w/u/"
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def office(parts):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def pdf(text):
    """A one-page PDF with a text layer."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += str(number).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n0000000000 65535 f \n"
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\nstartxref\n" + str(start).encode() + b"\n%%EOF"
    return bytes(out)


DOCX = office({"word/document.xml": f'<w:document {W}><w:body><w:p><w:r><w:t>Pressupost del projecte</w:t></w:r></w:p>'
               f'<w:p><w:r><w:t>Total</w:t><w:tab/><w:t>1200 EUR</w:t></w:r></w:p></w:body></w:document>'})
PPTX = office({f"ppt/slides/slide{n}.xml": f'<p:sld xmlns:p="p" {A}><a:p><a:r><a:t>Slide {n} roadmap</a:t></a:r></a:p></p:sld>'
               for n in (2, 1, 10)})
XLSX = office({"xl/workbook.xml": f'<workbook {S}><sheets><sheet name="Revenue"/></sheets></workbook>',
               "xl/sharedStrings.xml": f'<sst {S}><si><t>Month</t></si><si><t>Amount</t></si><si><t>January</t></si></sst>',
               "xl/worksheets/sheet1.xml": f'<worksheet {S}><sheetData><row><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
               f'<row><c r="A2" t="s"><v>2</v></c><c r="C2"><v>42</v></c></row></sheetData></worksheet>'})


def test_office_files_become_text_in_reading_order():
    document = extraction.extract(extraction.DOCX, DOCX)
    assert document["status"] == "ready" and document["pages"][0]["text"] == "Pressupost del projecte\nTotal\t1200 EUR"
    slides = extraction.extract(extraction.PPTX, PPTX)
    assert [page["text"] for page in slides["pages"]] == ["Slide 1 roadmap", "Slide 2 roadmap", "Slide 10 roadmap"]
    assert slides["pages"][2]["page"] == 3
    sheet = extraction.extract(extraction.XLSX, XLSX)
    assert sheet["pages"][0]["text"] == "Sheet: Revenue\nMonth\tAmount\nJanuary\t\t42"


def test_pdf_text_keeps_page_numbers_and_scans_have_none():
    result = extraction.extract("application/pdf", pdf("Quarterly results improved across every region"))
    assert result["status"] == "ready" and result["pages"][0]["page"] == 1
    assert "Quarterly results" in result["pages"][0]["text"]
    assert extraction.extract("application/pdf", pdf(""))["status"] == "no_text"
    assert extraction.extract("application/pdf", b"%PDF-1.4 broken")["status"] == "damaged"


def test_unsafe_and_oversized_archives_are_refused():
    entity = office({"word/document.xml": f'<!DOCTYPE d [<!ENTITY x "y">]><w:document {W}/>'})
    assert extraction.extract(extraction.DOCX, entity)["status"] == "unsafe"
    bomb = office({"word/document.xml": "<a>" + "x" * (extraction.MAX_UNZIPPED + 1) + "</a>"})
    assert extraction.extract(extraction.DOCX, bomb)["status"] == "too_large"
    assert extraction.extract(extraction.DOCX, b"PK\x03\x04 not a zip")["status"] == "damaged"
    assert extraction.extract("image/png", b"\x89PNG")["status"] == "unsupported"


def test_long_text_is_capped_and_says_so():
    result = extraction.extract("text/plain", ("word " * 100_000).encode())
    assert result["chars"] == extraction.MAX_CHARS and result["truncated"] is True


def test_extraction_runs_in_a_child_process_with_a_time_limit():
    import asyncio
    assert asyncio.run(extraction.extract_isolated(extraction.DOCX, DOCX))["status"] == "ready"
    assert asyncio.run(extraction.extract_isolated("text/plain", b"x" * 10, seconds=0.0001))["status"] == "timeout"


def test_limits_come_from_the_environment_within_bounds(monkeypatch):
    monkeypatch.setenv("EXTRACTION_MAX_CONCURRENT", "3")
    assert extraction._setting("EXTRACTION_MAX_CONCURRENT", 2, 1, 8) == 3
    monkeypatch.setenv("EXTRACTION_MAX_CONCURRENT", "50")
    assert extraction._setting("EXTRACTION_MAX_CONCURRENT", 2, 1, 8) == 8
    monkeypatch.setenv("EXTRACTION_MAX_CONCURRENT", "lots")
    assert extraction._setting("EXTRACTION_MAX_CONCURRENT", 2, 1, 8) == 2
    monkeypatch.delenv("EXTRACTION_MAX_CONCURRENT")
    assert extraction._setting("EXTRACTION_MAX_CONCURRENT", 2, 1, 8) == 2


def test_an_extraction_that_waits_too_long_for_a_slot_is_busy_and_frees_nothing(monkeypatch):
    async def run():
        monkeypatch.setattr(extraction, "SLOTS", asyncio.Semaphore(1))
        monkeypatch.setattr(extraction, "QUEUE_SECONDS", 0.05)
        await extraction.SLOTS.acquire()
        busy = await extraction.extract_isolated("text/plain", b"hello world, plenty of text here")
        extraction.SLOTS.release()
        done = await extraction.extract_isolated("text/plain", b"hello world, plenty of text here")
        return busy, done, extraction.SLOTS._value
    busy, done, free = asyncio.run(run())
    assert busy == {"status": "busy"} and done["status"] == "ready" and free == 1, "a slot is released after every run"


def test_endpoint_reads_only_signed_storage_links(settings):
    settings.supabase_url = PROJECT

    def storage(request):
        assert request.url.host == "project.supabase.co"
        return httpx.Response(200, content=DOCX)

    with client(settings, storage) as api:
        ok = api.post("/v1/files/extract", headers=AUTH, json={"url": SIGNED + "doc?token=t", "mime": extraction.DOCX})
        assert ok.status_code == 200 and ok.json()["status"] == "ready"
        assert api.post("/v1/files/extract", headers=AUTH, json={"url": "https://evil.test/x?token=t", "mime": extraction.DOCX}).status_code == 400
        assert api.post("/v1/files/extract", headers=AUTH, json={"url": SIGNED + "doc?token=t", "mime": "image/png"}).status_code == 400
        assert api.post("/v1/files/extract", json={"url": SIGNED + "doc?token=t", "mime": extraction.DOCX}).status_code == 401
        assert api.post("/v1/files/extract", headers=AUTH, json={"url": SIGNED, "mime": extraction.DOCX, "x": 1}).status_code == 400
