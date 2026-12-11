"""Transport for the shared, self-hosted gVisor interpreter."""

import asyncio
import base64
import csv
import os
import re
import secrets
from io import BytesIO
from pathlib import PurePath

from PIL import Image
from pypdf._configuration import apply_configuration
from pypdf.errors import PyPdfError

from document_edits import verify_pdf_graph
from document_inputs import PDF_LIMITS, pdf_reader
from document_security import RAW_LIMIT, DocumentError, decode, inspect_package
from protocol import GatewayError, encode, read_json

OUTPUT_BYTES = 1_048_576
CODE_BYTES = 24_000
WIRE_BYTES = 4 * ((RAW_LIMIT + 2) // 3) + 32_768
REPLY_BYTES = 2 * OUTPUT_BYTES * 4 // 3 + 16_384
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
FILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,69}\.[a-z0-9]{2,4}")
FORMATS = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xlsm": "application/vnd.ms-excel.sheet.macroenabled.12", "xls": "application/vnd.ms-excel",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "csv": "text/csv", "tsv": "text/tab-separated-values", "txt": "text/plain", "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
}
EDITABLE_OUTPUT = {"pdf", "docx", "xlsx", "pptx", "csv", "txt", "png"}


def valid_request(body):
    files, code = body.get("files"), body.get("code")
    if not isinstance(code, str) or not code.strip() or len(encode(code)) > CODE_BYTES or not isinstance(files, list) or len(files) > 3:
        raise GatewayError(400, "invalid_interpreter_request", "The requested document operation could not be prepared.")
    budget = RAW_LIMIT
    names = set()
    for file in files:
        if not isinstance(file, dict) or file.keys() != {"name", "base64"}:
            raise GatewayError(400, "invalid_interpreter_request", "The attached documents could not be prepared.")
        name = file["name"]
        if not isinstance(name, str) or not FILE.fullmatch(name) or name in names or PurePath(name).suffix[1:] not in FORMATS:
            raise GatewayError(400, "invalid_interpreter_request", "The attached documents could not be prepared.")
        try:
            budget -= len(decode(file["base64"], budget))
        except DocumentError:
            raise GatewayError(413, "interpreter_input_limit", "The attached documents exceed the processing limit.") from None
        names.add(name)
    return encode(body).encode()


def valid_result(stdout):
    try:
        result = read_json(stdout)
        if not isinstance(result, dict) or result.keys() != {"answer", "files"}:
            raise ValueError
        answer, files = result["answer"], result["files"]
        if not isinstance(answer, str) or len(answer.encode()) > 10_000 or not isinstance(files, list) or len(files) > 2:
            raise ValueError
        if any(ord(char) < 32 and char not in "\n\r\t" for char in answer):
            raise ValueError
        names = set()
        verified = []
        for item in files:
            name, encoded = item["name"], item["base64"]
            if not isinstance(name, str) or not FILE.fullmatch(name) or name in names:
                raise ValueError
            names.add(name)
            kind = PurePath(name).suffix[1:]
            if kind not in EDITABLE_OUTPUT:
                raise ValueError
            raw = decode(encoded, OUTPUT_BYTES)
            if kind in {"docx", "xlsx", "pptx"}:
                inspect_package(kind, raw, remaining=12_000_000)
            elif kind == "pdf":
                if not raw.startswith(b"%PDF-") or not raw.rstrip().endswith(b"%%EOF"):
                    raise ValueError
                with apply_configuration(**PDF_LIMITS), BytesIO(raw) as stream:
                    verify_pdf_graph(pdf_reader(stream).root_object, lambda: None)
            elif kind == "png":
                if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError
                with Image.open(BytesIO(raw)) as image:
                    if image.width * image.height > 16_000_000:
                        raise ValueError
                    image.verify()
            else:
                content = raw.decode("utf-8-sig")
                if kind == "csv":
                    for row in csv.reader(content.splitlines(keepends=True), strict=True):
                        if any(re.match(r"^\s*[=@+-]", cell) and not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", cell.strip())
                               for cell in row):
                            raise ValueError
            verified.append({"name": name, "size": len(raw), "mime": FORMATS[kind],
                             "base64": base64.b64encode(raw).decode()})
        if not verified and not answer.strip():
            raise ValueError
        return {"answer": answer, "files": verified}
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError, OSError, SyntaxError,
            PyPdfError, Image.DecompressionBombError, csv.Error):
        raise GatewayError(422, "interpreter_result_invalid", "The document operation did not produce a verified result.") from None


class Interpreter:
    def __init__(self):
        image = os.environ.get("GATEWAY_INTERPRETER_IMAGE", "")
        self.image = image if IMAGE.fullmatch(image) else None
        self.env = {"PATH": os.environ.get("PATH", "")}
        socket = os.environ.get("GATEWAY_INTERPRETER_DOCKER_SOCKET")
        if socket is not None and not socket.startswith("/"):
            self.image = None
        # Skip Docker contexts and remote TCP endpoints. The daemon must be local.
        self.env["DOCKER_HOST"] = "unix://" + socket if socket and socket.startswith("/") else "unix:///var/run/docker.sock"

    def command(self, name):
        return ("docker", "run", "--rm", "--pull=never", "--runtime=runsc", "--name", name,
                "--network=none", "--read-only", "--cap-drop=ALL", "--cap-add=SETUID", "--cap-add=SETGID",
                "--security-opt=no-new-privileges", "--pids-limit=48", "--cpus=1", "--memory=768m",
                "--memory-swap=768m", "--ulimit", "fsize=4194304:4194304", "--log-driver=none",
                "--tmpfs", "/inputs:rw,nosuid,nodev,noexec,size=8m,mode=0755",
                "--tmpfs", "/output:rw,nosuid,nodev,noexec,size=32m,uid=65532,gid=65532,mode=0755",
                "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m,uid=65532,gid=65532,mode=0700",
                "-i", self.image)

    async def execute(self, body):
        if not self.image:
            raise GatewayError(503, "interpreter_unavailable", "Document processing is temporarily unavailable.")
        payload = valid_request(body)
        name = "resolty-" + secrets.token_hex(16)
        process = None
        try:
            async with asyncio.timeout(22):
                process = await asyncio.create_subprocess_exec(
                    *self.command(name), env=self.env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                process.stdin.write(payload)
                await process.stdin.drain()
                process.stdin.close()
                try:
                    await process.stdout.readexactly(REPLY_BYTES + 1)
                except asyncio.IncompleteReadError as exc:
                    await process.wait()
                    if process.returncode == 125:
                        raise GatewayError(503, "interpreter_unavailable", "Document processing is temporarily unavailable.") from None
                    if process.returncode:
                        raise GatewayError(422, "interpreter_failed", "The document operation could not be completed.") from None
                    return await asyncio.to_thread(valid_result, exc.partial)
                raise GatewayError(422, "interpreter_result_limit", "The generated result exceeds the download limit.")
        except (OSError, BrokenPipeError, ConnectionResetError, NotImplementedError):
            raise GatewayError(503, "interpreter_unavailable", "Document processing is temporarily unavailable.") from None
        except TimeoutError:
            raise GatewayError(503, "interpreter_timeout", "The document operation ran out of time.") from None
        finally:
            if process is not None and process.returncode is None:
                cleanup = asyncio.create_task(self.remove(name, process))
                await asyncio.shield(cleanup)

    async def remove(self, name, process):
        try:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            removal = await asyncio.create_subprocess_exec(
                "docker", "rm", "-f", name, env=self.env,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(removal.wait(), 4)
            except TimeoutError:
                removal.kill()
                await removal.wait()
        except (ProcessLookupError, OSError):
            pass
