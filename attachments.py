"""Chat attachments the App references by short-lived signed Storage links.

The App no longer sends file bytes in the request body, which Vercel caps at a few megabytes. It sends a signed
link to the file in the private chat-attachments bucket; the Router downloads it, checks its type, and replaces the
reference with the same inline part it accepted before. Quotes, fingerprints and provider adapters see inline data.
Only links to the configured Supabase project's chat-attachments bucket are followed.
"""
import asyncio
import base64
from urllib.parse import urlsplit

import httpx

from protocol import GatewayError

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES = 5
DOWNLOAD_SECONDS = 20
BUCKET_PATH = "/storage/v1/object/sign/chat-attachments/"

OFFICE = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
}
TEXT = {"text/plain": "txt", "text/csv": "csv", "text/tab-separated-values": "tsv"}
IMAGES = {"image/png", "image/jpeg", "image/webp", "image/gif"}

# Input kinds a model lists in its capabilities to read each type.
KINDS = {"application/pdf": "pdf", **{mime: "office" for mime in OFFICE}, **{mime: "text_file" for mime in TEXT},
         **{mime: "image" for mime in IMAGES}}
EXTENSIONS = {"application/pdf": "pdf", **OFFICE, **TEXT}


def invalid(message):
    return GatewayError(400, "invalid_request", message)


def kind(mime):
    return KINDS.get(mime)


def matches(mime, data):
    """Whether the bytes are really of this type. Text must be UTF-8 without NUL bytes."""
    if mime == "application/pdf":
        return data.startswith(b"%PDF-")
    if mime in OFFICE:
        return data.startswith(b"PK\x03\x04")
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if mime == "image/gif":
        return data[:6] in {b"GIF87a", b"GIF89a"}
    if mime in TEXT:
        if b"\x00" in data:
            return False
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return False
        return True
    return False


def text_of(data_url):
    """The UTF-8 text of an inline text/* data URL, without a byte-order mark."""
    return base64.b64decode(data_url.split(",", 1)[1]).decode("utf-8").removeprefix("﻿")


def filename_for(name, mime):
    """The filename with the extension providers use to recognize the type."""
    extension = EXTENSIONS.get(mime)
    if extension and not name.lower().endswith("." + extension):
        return name + "." + extension
    return name


def storage_link(settings, url):
    """Whether the URL is a signed link into this project's chat-attachments bucket."""
    if not isinstance(url, str) or len(url) > 2048 or not settings.supabase_url:
        return False
    link, project = urlsplit(url), urlsplit(settings.supabase_url)
    return (link.scheme == project.scheme and link.scheme in {"https", "http"} and link.netloc == project.netloc
            and not link.username and not link.password and not link.fragment
            and link.path.startswith(BUCKET_PATH) and ".." not in link.path and link.query.startswith("token="))


def references(body):
    return [part for message in body["messages"] if isinstance(message["content"], list)
            for part in message["content"] if part.get("type") == "file" and "file_url" in part["file"]]


async def download(client, url, mime):
    try:
        async with client.stream("GET", url, timeout=DOWNLOAD_SECONDS, follow_redirects=False) as response:
            if response.status_code != 200:
                raise GatewayError(409, "attachment_unavailable", "An attachment link expired or is unavailable.")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_FILE_BYTES:
                    raise invalid("Each attachment must be 5 MB or smaller.")
    except httpx.HTTPError:
        # 409 like an expired link: the App treats this code and status as refused before admission.
        raise GatewayError(409, "attachment_unavailable", "An attachment could not be read. Try again.") from None
    if not data or not matches(mime, bytes(data[:4096]) if mime not in TEXT else bytes(data)):
        raise invalid("An attachment does not match its file type.")
    return bytes(data)


async def materialize(client, settings, body):
    """Download every linked attachment and replace its reference with inline data, in place."""
    parts = references(body)
    if not parts:
        return
    if len(parts) > MAX_FILES:
        raise invalid(f"Attach up to {MAX_FILES} files.")
    for part in parts:
        if not storage_link(settings, part["file"]["file_url"]):
            raise invalid("Attachments must be signed links to the chat attachment store.")
    contents = await asyncio.gather(*(download(client, part["file"]["file_url"], part["file"]["mime_type"]) for part in parts))
    for part, data in zip(parts, contents):
        file = part.pop("file")
        inline = "data:" + file["mime_type"] + ";base64," + base64.b64encode(data).decode()
        if kind(file["mime_type"]) == "image":
            part.update(type="image_url", image_url={"url": inline})
        else:
            part.update(type="file", file={"filename": file["filename"], "file_data": inline})
