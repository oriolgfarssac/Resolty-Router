"""Files the model creates in its provider's own sandbox (OpenAI Code Interpreter, Anthropic code execution).

The Router reserves one sandbox session and a bounded number of code steps per reply, then copies
the files the model returned, removes the provider copies, and streams them to the App.
"""

import base64
import re

import httpx

# Code steps reserved per reply. Each step re-reads the prompt and earlier step results.
CODE_STEPS = 6
CODE_RESULT_TOKENS = 4_000
# The App stores at most three generated files of 1 MiB each on one reply.
MAX_FILES = 3
MAX_FILE_BYTES = 1_048_576
DOWNLOAD_SECONDS = 20
MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "csv": "text/csv",
    "txt": "text/plain",
    "png": "image/png",
}
SIGNATURES = {"pdf": b"%PDF-", "docx": b"PK\x03\x04", "xlsx": b"PK\x03\x04", "pptx": b"PK\x03\x04",
              "png": b"\x89PNG\r\n\x1a\n"}
INSTRUCTIONS = ("When a downloadable file would help the user, or the user asks for one, create it with code execution "
                "as a PDF, Word (.docx), Excel (.xlsx), PowerPoint (.pptx), CSV, PNG or text file of at most 1 MB. "
                "{where} The file is attached to your reply for download, so do not paste its full contents.")
# OpenAI reports created files only through the sandbox link the model writes, so it links each file
# once; the App replaces that link with the attached download. Claude's files are found without links.
WHERE = {"openai": "Save it under /mnt/data and link it once in your reply as [name](sandbox:/mnt/data/name).",
         "anthropic": "Save it at the top level of $OUTPUT_DIR. Refer to it by name only, without links or paths."}
ANTHROPIC_SKILLS = ("pptx", "xlsx", "docx", "pdf")


# Formats in the order that names what the user receives: a chart image saved for a deck is still a deck.
FORMAT_ORDER = ("pptx", "xlsx", "docx", "pdf", "csv", "txt", "png")


def code_format(code):
    """The file format the sandbox code is writing, from the extensions it names, or None."""
    found = set(re.findall(r"\.(pptx|xlsx|docx|pdf|csv|txt|png)\b", code.lower())) if isinstance(code, str) else set()
    return next((kind for kind in FORMAT_ORDER if kind in found), None)


def supported(model):
    return model.file_creation


def instructions(provider):
    return INSTRUCTIONS.format(where=WHERE[provider])


def public_name(filename):
    """A short lowercase name the App accepts, keeping a supported extension, or None."""
    if not isinstance(filename, str):
        return None
    stem, dot, extension = filename.rsplit("/", 1)[-1].rpartition(".")
    extension = extension.lower()
    if not dot or extension not in MIME:
        return None
    stem = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:70] or "file"
    return f"{stem}.{extension}"


def artifact(filename, content):
    name = public_name(filename)
    if not name or not 0 < len(content) <= MAX_FILE_BYTES:
        return None
    extension = name.rsplit(".", 1)[1]
    if not content.startswith(SIGNATURES.get(extension, b"")):
        return None
    if extension in {"csv", "txt"}:
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return {"name": name, "mime": MIME[extension], "size": len(content),
            "base64": base64.b64encode(content).decode("ascii")}


async def read_limited(response):
    if not response.is_success:
        return None
    data = bytearray()
    async for chunk in response.aiter_bytes():
        data.extend(chunk)
        if len(data) > MAX_FILE_BYTES:
            return None
    return bytes(data)


async def collect(client, model, settings, references, containers=()):
    """Copy up to MAX_FILES provider files, then delete the provider copies.

    Returns (artifacts, skipped). The newest file of each name wins: a model that fixes its code and
    saves the file again replaces the earlier version, which is not reported as lost. Files of an
    unsupported type (a helper script, notes) are reported only when no file could be delivered.
    """
    if model.provider == "openai" and not references and containers:
        # The model did not link its file; the container still lists what it wrote.
        references = await openai_listed(client, settings, containers)
    fetch = openai_file if model.provider == "openai" else anthropic_file
    artifacts, names, seen = [], set(), set()
    failed = unsupported = over = 0
    for reference in reversed(references):
        key = (reference.get("container_id"), reference["file_id"])
        if key in seen:
            continue
        seen.add(key)
        try:
            fetched = await fetch(client, settings, reference)
        except httpx.HTTPError:
            fetched = None
        if fetched is None:
            failed += 1
            continue
        filename, content = fetched
        name = public_name(filename)
        if name is None:
            unsupported += 1
        elif name in names:
            continue
        elif len(artifacts) >= MAX_FILES:
            over += 1
        elif file := artifact(filename, content):
            names.add(name)
            artifacts.append(file)
        else:
            failed += 1
    await discard(client, model, settings, references, containers)
    return artifacts[::-1], failed + over + (0 if artifacts else unsupported)


async def openai_listed(client, settings, containers):
    """Files the model wrote under /mnt/data, deliverable formats first."""
    headers = {"Authorization": f"Bearer {settings.keys['openai']}"}
    found = []
    for container in containers:
        try:
            response = await client.get(f"https://api.openai.com/v1/containers/{container}/files",
                                        headers=headers, timeout=DOWNLOAD_SECONDS)
            items = response.json().get("data") if response.is_success else None
        except (httpx.HTTPError, ValueError, AttributeError):
            continue
        for item in items if isinstance(items, list) else []:
            path = item.get("path") if isinstance(item, dict) else None
            name = public_name(path.rsplit("/", 1)[-1]) if isinstance(path, str) and path.startswith("/mnt/data/") else None
            if name and item.get("source") != "user" and isinstance(item.get("id"), str):
                found.append({"file_id": item["id"], "container_id": container, "filename": path.rsplit("/", 1)[-1],
                              "rank": FORMAT_ORDER.index(name.rsplit(".", 1)[1])})
    found.sort(key=lambda reference: reference["rank"])
    return found


async def openai_file(client, settings, reference):
    headers = {"Authorization": f"Bearer {settings.keys['openai']}"}
    url = f"https://api.openai.com/v1/containers/{reference['container_id']}/files/{reference['file_id']}/content"
    async with client.stream("GET", url, headers=headers, timeout=DOWNLOAD_SECONDS) as response:
        content = await read_limited(response)
    return (reference.get("filename"), content) if content else None


def anthropic_headers(settings):
    return {"x-api-key": settings.keys["anthropic"], "anthropic-version": "2023-06-01"}


async def anthropic_file(client, settings, reference):
    url = f"https://api.anthropic.com/v1/files/{reference['file_id']}"
    metadata = await client.get(url, headers=anthropic_headers(settings), timeout=DOWNLOAD_SECONDS)
    if not metadata.is_success:
        return None
    details = metadata.json()
    if details.get("downloadable") is False or not isinstance(details.get("size_bytes", 0), int) \
            or details.get("size_bytes", 0) > MAX_FILE_BYTES:
        return None
    async with client.stream("GET", url + "/content", headers=anthropic_headers(settings), timeout=DOWNLOAD_SECONDS) as response:
        content = await read_limited(response)
    return (details.get("filename"), content) if content else None


async def discard(client, model, settings, references, containers=()):
    """Remove provider copies so generated files are not retained outside Resolty."""
    if model.provider == "openai":
        headers = {"Authorization": f"Bearer {settings.keys['openai']}"}
        targets = {f"https://api.openai.com/v1/containers/{container}"
                   for container in {*containers, *(reference.get("container_id") for reference in references)} if container}
    else:
        headers = anthropic_headers(settings)
        targets = {f"https://api.anthropic.com/v1/files/{reference['file_id']}" for reference in references}
    for url in targets:
        try:
            await client.delete(url, headers=headers, timeout=10)
        except httpx.HTTPError:
            pass
