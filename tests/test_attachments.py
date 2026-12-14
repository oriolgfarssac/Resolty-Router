"""Attachments the App sends as signed Storage links, downloaded by the Router (mocked Storage and providers)."""

import base64
import json

import httpx
import pytest

import attachments
from ledger import MemoryLedger
from test_gateway import AUTH, PAID, client, get_quote, quote_headers, settings  # noqa: F401

PROJECT = "https://project.supabase.co"
SIGNED = PROJECT + "/storage/v1/object/sign/chat-attachments/w/u/"
DOCX = b"PK\x03\x04\x14\x00\x06\x00\x08\x00\xa1\xb2" + bytes(range(128, 256)) * 2
XLSX = b"PK\x03\x04\x14\x00\x06\x00\x08\x00\xc3\xd4" + bytes(range(200, 256)) * 3
CSV = "name,amount\nAda,3\n".encode()
# Real documents are binary: these bytes are not UTF-8, as in an actual PDF or ZIP-based Office file.
PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n" + bytes(range(256))

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def linked(name, mime, key):
    return {"type": "file", "file": {"filename": name, "file_url": SIGNED + key + "?token=signed", "mime_type": mime}}


def payload(model, *files):
    return {"model": model, "messages": [{"role": "user", "content": [{"type": "text", "text": "Summarize"}, *files]}],
            "max_tokens": 64}


def openai_reply(request):
    if request.url.path == "/v1/responses/input_tokens":
        return httpx.Response(200, json={"input_tokens": 300})
    return httpx.Response(200, json={
        "id": "resp-files", "model": json.loads(request.content)["model"], "status": "completed",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "Read them."}]}],
        "usage": {"input_tokens": 300, "output_tokens": 4, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
    })


def run(settings, provider, stored, body):
    """Quote and send `body`; `stored` maps a Storage object key to its bytes. Returns (response, provider calls, downloads)."""
    settings.supabase_url = PROJECT
    calls, downloads = [], []

    def endpoint(request):
        if request.url.host == "project.supabase.co":
            key = request.url.path.rsplit("/", 1)[1]
            downloads.append(key)
            return httpx.Response(200, content=stored[key]) if key in stored else httpx.Response(400, json={"error": "expired"})
        calls.append(json.loads(request.content))
        return provider(request)

    with client(settings, endpoint, ledger=MemoryLedger()) as api:
        quote = api.post("/v1/chat/quote", headers=PAID, json=body)
        if quote.status_code != 200:
            return quote, calls, downloads
        response = api.post("/v1/chat/completions", headers=quote_headers(quote.json()), json=body)
    return response, calls, downloads


def test_limits_announce_storage_links(settings):
    with client(settings, openai_reply) as api:
        limits = api.get("/v1/attachments/limits", headers=AUTH).json()
    assert limits["transport"] == "storage_url"
    assert limits["file_bytes"] == 5 * 1024 * 1024 and limits["files"] == 5


def test_openai_reads_linked_word_excel_and_csv(settings):
    body = payload("openai/gpt-6.2-astra", linked("brief", DOCX_MIME, "a"), linked("q3.xlsx", XLSX_MIME, "b"),
                   linked("rows.csv", "text/csv", "c"))
    response, calls, downloads = run(settings, openai_reply, {"a": DOCX, "b": XLSX, "c": CSV}, body)
    assert response.status_code == 200, response.text
    # The quote and the reply each download the files, and the provider counts and reads the same input.
    assert sorted(downloads) == ["a", "a", "b", "b", "c", "c"]
    assert calls[0]["input"] == calls[1]["input"]
    files = [part for part in calls[1]["input"][0]["content"] if part["type"] == "input_file"]
    assert [part["filename"] for part in files] == ["brief.docx", "q3.xlsx", "rows.csv"]
    assert files[0]["file_data"] == "data:" + DOCX_MIME + ";base64," + base64.b64encode(DOCX).decode()
    assert files[2]["file_data"].startswith("data:text/csv;base64,")


def test_claude_reads_csv_as_text_and_refuses_word(settings):
    model = next(id for id, entry in settings.models.items() if entry.provider == "anthropic" and "text_file" in entry.capabilities)

    def endpoint(request):
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 120})
        return httpx.Response(200, json={
            "id": "msg", "type": "message", "role": "assistant", "model": settings.models[model].native,
            "content": [{"type": "text", "text": "Two rows."}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 120, "output_tokens": 3},
        })

    response, calls, _ = run(settings, endpoint, {"c": CSV}, payload(model, linked("rows.csv", "text/csv", "c")))
    assert response.status_code == 200, response.text
    assert calls[-1]["messages"][0]["content"][1] == {"type": "text", "text": "Attached file rows.csv:\n\n" + CSV.decode()}

    refused, calls, downloads = run(settings, endpoint, {"a": DOCX}, payload(model, linked("brief.docx", DOCX_MIME, "a")))
    assert refused.status_code == 400 and not calls and not downloads


def test_gemini_reads_tsv_as_plain_text(settings):
    model = next(id for id, entry in settings.models.items() if entry.provider == "google" and "text_file" in entry.capabilities)
    native = settings.models[model].native

    def endpoint(request):
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 50})
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "Read."}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 2, "totalTokenCount": 52},
            "modelVersion": native,
        })

    tsv = "a\tb\n1\t2\n".encode()
    response, calls, _ = run(settings, endpoint, {"t": tsv}, payload(model, linked("data.tsv", "text/tab-separated-values", "t")))
    assert response.status_code == 200, response.text
    part = calls[-1]["contents"][0]["parts"][1]
    assert part == {"inlineData": {"mimeType": "text/plain", "data": base64.b64encode(tsv).decode()}}


@pytest.mark.parametrize("url", [
    "https://evil.example/storage/v1/object/sign/chat-attachments/w/u/a?token=x",
    PROJECT + "/storage/v1/object/sign/other-bucket/a?token=x",
    PROJECT + "/storage/v1/object/public/chat-attachments/a",
    "https://user:pass@project.supabase.co/storage/v1/object/sign/chat-attachments/a?token=x",
    PROJECT + "/storage/v1/object/sign/chat-attachments/../secrets?token=x",
])
def test_only_signed_links_to_the_attachment_bucket_are_fetched(settings, url):
    body = payload("openai/gpt-6.2-astra", {"type": "file", "file": {"filename": "a.pdf", "file_url": url, "mime_type": "application/pdf"}})
    response, calls, downloads = run(settings, openai_reply, {"a": PDF}, body)
    assert response.status_code == 400 and not calls and not downloads


def test_a_file_that_is_not_its_type_is_refused(settings):
    response, calls, _ = run(settings, openai_reply, {"a": b"MZ\x90\x00 not a document"},
                             payload("openai/gpt-6.2-astra", linked("brief.docx", DOCX_MIME, "a")))
    assert response.status_code == 400 and not calls
    response, calls, _ = run(settings, openai_reply, {"c": b"name\x00binary"},
                             payload("openai/gpt-6.2-astra", linked("rows.csv", "text/csv", "c")))
    assert response.status_code == 400 and not calls


def test_files_over_5_mb_and_expired_links_are_refused(settings):
    big = b"%PDF-" + b"x" * attachments.MAX_FILE_BYTES
    response, calls, _ = run(settings, openai_reply, {"a": big}, payload("openai/gpt-6.2-astra", linked("big.pdf", "application/pdf", "a")))
    assert response.status_code == 400 and not calls
    response, calls, _ = run(settings, openai_reply, {}, payload("openai/gpt-6.2-astra", linked("gone.pdf", "application/pdf", "a")))
    assert response.status_code == 409 and response.json()["error"]["type"] == "attachment_unavailable" and not calls


def test_more_than_five_linked_files_are_refused(settings):
    files = [linked(f"{n}.csv", "text/csv", str(n)) for n in range(6)]
    response, calls, downloads = run(settings, openai_reply, {str(n): CSV for n in range(6)}, payload("openai/gpt-6.2-astra", *files))
    assert response.status_code == 400 and not calls and not downloads


def test_inline_word_files_remain_accepted(settings):
    inline = {"type": "file", "file": {"filename": "brief.docx",
                                      "file_data": "data:" + DOCX_MIME + ";base64," + base64.b64encode(DOCX).decode()}}
    response, calls, _ = run(settings, openai_reply, {}, payload("openai/gpt-6.2-astra", inline))
    assert response.status_code == 200, response.text
    assert calls[-1]["input"][0]["content"][1]["filename"] == "brief.docx"


def test_deepseek_flash_reads_images_inline_and_text_files_as_text(settings):
    png = b"\x89PNG\r\n\x1a\n" + b"pixels" * 10

    def endpoint(request):
        assert request.url.host == "api.deepseek.com"
        return httpx.Response(200, json={
            "id": "chat-files", "object": "chat.completion", "model": "deepseek-flash",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Read both."}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 900, "completion_tokens": 3, "total_tokens": 903},
        })

    body = payload("deepseek/deepseek-v4.1-flash", linked("chart.png", "image/png", "i"), linked("rows.csv", "text/csv", "c"))
    response, calls, _ = run(settings, endpoint, {"i": png, "c": CSV}, body)
    assert response.status_code == 200, response.text
    assert calls[-1]["messages"][0]["content"] == [
        {"type": "text", "text": "Summarize"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
        {"type": "text", "text": "Attached file rows.csv:\n\n" + CSV.decode()},
    ]
    refused, calls, _ = run(settings, endpoint, {"c": CSV}, payload("deepseek/deepseek-v4-pro", linked("rows.csv", "text/csv", "c")))
    assert refused.status_code == 400 and not calls


def deepseek_files_run(settings, upload_status=None):
    """DeepSeek with its Files API mocked. Returns (response, uploads, chat payloads, deleted IDs)."""
    settings.supabase_url = PROJECT
    uploads, chats, deleted = [], [], []
    stored = {"p": PDF, "x": XLSX, "c": CSV}

    def endpoint(request):
        if request.url.host == "project.supabase.co":
            return httpx.Response(200, content=stored[request.url.path.rsplit("/", 1)[1]])
        if request.url.path == "/files" and request.method == "POST":
            body = request.read()
            uploads.append(body)
            if upload_status and b"q3.xlsx" in body:
                return httpx.Response(upload_status, json={"error": {"message": "unreadable"}})
            return httpx.Response(200, json={"id": f"file-api-{len(uploads)}", "object": "file", "bytes": len(body)})
        if request.method == "DELETE":
            deleted.append(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(200, json={"deleted": True})
        chats.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "chat-docs", "object": "chat.completion", "model": "deepseek-flash",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Read."}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4000, "completion_tokens": 2, "total_tokens": 4002},
        })

    body = payload("deepseek/deepseek-v4.1-flash", linked("report.pdf", "application/pdf", "p"),
                   linked("q3.xlsx", XLSX_MIME, "x"), linked("rows.csv", "text/csv", "c"))
    with client(settings, endpoint, ledger=MemoryLedger()) as api:
        quote = api.post("/v1/chat/quote", headers=PAID, json=body)
        assert quote.status_code == 200, quote.text
        # A quote never uploads: DeepSeek bills parsing at upload.
        assert not uploads
        response = api.post("/v1/chat/completions", headers=quote_headers(quote.json()), json=body)
    return response, uploads, chats, deleted


def test_deepseek_flash_reads_pdf_and_excel_through_its_files_api(settings):
    response, uploads, chats, deleted = deepseek_files_run(settings)
    assert response.status_code == 200, response.text
    # PDF parses as text; Excel converts to Markdown (user_data, not billed). Both expire within the hour.
    pdf, sheet = sorted(uploads, key=lambda body: b"report.pdf" not in body)
    assert b'name="purpose"\r\n\r\ntext_recognition' in pdf and b'name="purpose"\r\n\r\nuser_data' in sheet
    assert pdf.index(b'name="purpose"') < pdf.index(b'name="file"')
    assert b'name="expires_after[seconds]"\r\n\r\n3600' in pdf
    content = chats[0]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "Summarize"}
    assert sorted(part["file_id"] for part in content[1:3]) == ["file-api-1", "file-api-2"]
    assert content[3] == {"type": "text", "text": "Attached file rows.csv:\n\n" + CSV.decode()}
    # The uploads are deleted when the reply ends, and the customer pays the reported tokens.
    assert sorted(deleted) == ["file-api-1", "file-api-2"]
    assert response.json()["usage"]["prompt_tokens"] == 4000


def test_a_failed_deepseek_upload_releases_the_hold_and_leaves_no_file(settings):
    response, uploads, chats, deleted = deepseek_files_run(settings, upload_status=400)
    assert response.status_code == 422 and response.json()["error"]["type"] == "attachment_unreadable"
    assert len(uploads) == 2 and not chats
    assert deleted == ["file-api-1"] or deleted == ["file-api-2"]
