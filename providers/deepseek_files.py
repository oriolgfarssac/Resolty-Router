"""Documents DeepSeek reads through its Files API: PDF, Word, PowerPoint and Excel.

DeepSeek parses a document while it is uploaded and returns its file ID only once parsing succeeded, so the
chat request can reference it at once. Each upload expires after an hour at DeepSeek; the Router also deletes it
when the reply ends. The customer pays the input tokens DeepSeek reports for the reply. DeepSeek's per-page
parsing fee for PDF, Word and PowerPoint ($0.225 per 1,000 pages) is billed at upload and reported on no request
or file, so Resolty absorbs it. Excel and text uploads (purpose user_data) are not billed by DeepSeek.
"""
import asyncio
import base64
import re
from decimal import Decimal

import httpx

from protocol import GatewayError

URL = "https://api.deepseek.com/files"
UPLOAD_SECONDS = 130  # DeepSeek parses for at most 120 seconds, then answers 504.
EXPIRES_SECONDS = 3600  # The shortest expiry DeepSeek allows.
PURPOSES = {
    "application/pdf": "text_recognition",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "text_recognition",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "text_recognition",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "user_data",
}


# DeepSeek's parsing fee per page, and a bound on pages: a PDF's own page objects, or for Word and PowerPoint one
# page per 2 KB of the (compressed) file, far above what such files hold. Resolty absorbs the fee, but every
# reply's exposure includes it, so it is never unprotected provider spending.
PAGE_FEE_USD = Decimal("0.000225")
BYTES_PER_PAGE = 2048
PDF_PAGE = re.compile(rb"/Type\s*/Page(?![a-zA-Z])")


def page_bound(part):
    data = base64.b64decode(part["file"]["file_data"].split(",", 1)[1])
    pages = len(PDF_PAGE.findall(data)) if mime_of(part) == "application/pdf" else 0
    # A PDF without readable page objects (compressed object streams) falls back to the size bound.
    return pages or len(data) // BYTES_PER_PAGE + 1


def fee_bound(model, body):
    """The most DeepSeek may bill for parsing this reply's documents (Excel is not billed)."""
    if model.provider != "deepseek":
        return Decimal(0)
    parts = [part for part in uploads_needed(body) if PURPOSES[mime_of(part)] == "text_recognition"]
    return sum((page_bound(part) * PAGE_FEE_USD for part in parts), Decimal(0))


def headers(settings):
    return {"Authorization": f"Bearer {settings.keys['deepseek']}"}


def mime_of(part):
    return part["file"]["file_data"][5:].split(";", 1)[0]


def uploads_needed(body):
    """The document parts DeepSeek must receive through its Files API, in message order."""
    return [part for message in body["messages"] if isinstance(message["content"], list)
            for part in message["content"] if part["type"] == "file" and mime_of(part) in PURPOSES]


async def upload(client, settings, part):
    file = part["file"]
    mime = mime_of(part)
    data = base64.b64decode(file["file_data"].split(",", 1)[1])
    # DeepSeek requires purpose before the file field; httpx writes data fields before files.
    form = {"purpose": PURPOSES[mime], "expires_after[anchor]": "created_at", "expires_after[seconds]": str(EXPIRES_SECONDS)}
    try:
        response = await client.post(URL, headers=headers(settings), data=form,
                                     files={"file": (file["filename"], data, mime)}, timeout=UPLOAD_SECONDS)
    except httpx.HTTPError:
        raise GatewayError(503, "attachment_unavailable", "DeepSeek could not receive an attachment. Try again.") from None
    if response.status_code in {400, 413, 415, 422}:
        raise GatewayError(422, "attachment_unreadable",
                           f"DeepSeek could not read {file['filename']}. Check the file or choose another model.")
    if not response.is_success:
        raise GatewayError(503, "attachment_unavailable", "DeepSeek could not read an attachment right now. Try again.")
    file_id = response.json().get("id")
    if not isinstance(file_id, str) or not file_id.startswith("file-"):
        raise GatewayError(503, "attachment_unavailable", "DeepSeek returned an invalid file. Try again.")
    return file_id


async def delete(client, settings, file_ids):
    """Remove uploads; expiry removes any this misses within the hour."""
    async def remove(file_id):
        try:
            await client.delete(f"{URL}/{file_id}", headers=headers(settings), timeout=10)
        except httpx.HTTPError:
            pass
    await asyncio.gather(*(remove(file_id) for file_id in file_ids))


async def prepare(client, settings, body):
    """Upload the documents in parallel. Returns the body DeepSeek receives and the uploaded file IDs."""
    parts = uploads_needed(body)
    if not parts:
        return body, []
    results = await asyncio.gather(*(upload(client, settings, part) for part in parts), return_exceptions=True)
    uploaded = [result for result in results if isinstance(result, str)]
    failure = next((result for result in results if isinstance(result, BaseException)), None)
    if failure is not None:
        await delete(client, settings, uploaded)
        raise failure
    ids = {id(part): file_id for part, file_id in zip(parts, results)}
    messages = [{**message, "content": [{"type": "file", "file_id": ids[id(part)]} if id(part) in ids else part
                                        for part in message["content"]]}
                if isinstance(message["content"], list) else message for message in body["messages"]]
    return {**body, "messages": messages}, uploaded
