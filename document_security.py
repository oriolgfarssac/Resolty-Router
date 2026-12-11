"""Decode bounded file payloads and validate generated Office packages."""

import base64
import binascii
import re
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from lxml import etree

RAW_LIMIT = 3 * 1024 * 1024
ROOTS = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
BLOCKED = {"activex", "externallinks", "querytables", "embeddings", "scripts", "basic"}
BLOCKED_WORD = re.compile(r"\b(?:DDEAUTO|DDE|INCLUDETEXT|INCLUDEPICTURE|DATABASE|LINK)\b", re.I)
BLOCKED_FORMULA = re.compile(r"\b(?:WEBSERVICE|RTD|CALL|REGISTER\.ID)\s*\(|\|[^!]*!|https?://", re.I)
SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
ADDRESS = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")


class DocumentError(ValueError):
    pass


def decode(value, remaining):
    if not isinstance(value, str) or len(value) > 4 * ((remaining + 2) // 3):
        raise DocumentError("The attached documents exceed the upload limit.")
    try:
        content = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise DocumentError("An attached file could not be opened.") from None
    if not content or len(content) > remaining:
        raise DocumentError("The attached documents exceed the upload limit.")
    return content


def column_index(name):
    result = 0
    for letter in name:
        result = result * 26 + ord(letter) - 64
    return result


def inspect_package(kind, content, remaining):
    """Validate metadata and active features without interpreting worksheet values."""
    try:
        with ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            names = {member.filename for member in members}
            used = sum(member.file_size for member in members)
            if used > remaining or len(members) > 512 or len(names) != len(members) or ROOTS[kind] not in names:
                raise DocumentError("The document archive is invalid or exceeds its processing limit.")
            if "[Content_Types].xml" not in names:
                raise DocumentError("The Office file is invalid.")
            for entry in members:
                name = entry.filename.lower()
                path = PurePosixPath(name)
                embedded = kind == "pptx" and path.parent.as_posix() == "ppt/embeddings" and path.suffix == ".xlsx"
                if (path.is_absolute() or "\\" in name or ":" in name or ".." in path.parts or entry.flag_bits & 1
                        or entry.compress_type not in {0, 8}
                        or (BLOCKED & set(path.parts) and not embedded)
                        or name.endswith("connections.xml") or "vbaproject" in name):
                    raise DocumentError("The document contains unsupported active or external content.")
                if embedded:
                    if entry.file_size > RAW_LIMIT:
                        raise DocumentError("An embedded chart workbook is too large.")
                    used += inspect_package("xlsx", archive.read(entry), remaining - used)
                if name.endswith((".xml", ".rels")):
                    with archive.open(entry) as source:
                        inspect_xml(source, name)
    except (BadZipFile, KeyError, etree.LxmlError, ValueError, OSError) as exc:
        if isinstance(exc, DocumentError):
            raise
        raise DocumentError("The document archive could not be safely opened.") from None
    return used


def inspect_xml(source, name):
    # Keep formula children until their enclosing cell has been examined.
    for index, (_, node) in enumerate(etree.iterparse(source, events=("end",), resolve_entities=False,
                                                     load_dtd=False, no_network=True)):
        if index == 0 and node.getroottree().docinfo.doctype:
            raise DocumentError("Documents with XML entity declarations are unsupported.")
        tag = node.tag.rsplit("}", 1)[-1]
        if name.endswith(".rels") and node.get("TargetMode", "").casefold() == "external":
            raise DocumentError("Documents with external relationships are unsupported.")
        if tag in {"instrText", "fldSimple"} and BLOCKED_WORD.search(
            node.text or next((v for k, v in node.attrib.items() if k.endswith("}instr")), ""),
        ):
            raise DocumentError("Documents with external Word fields are unsupported.")
        if node.get("action", "").casefold().startswith(("ppaction://program", "ppaction://ole")):
            raise DocumentError("Documents with executable actions are unsupported.")
        if node.tag == SHEET + "c":
            coordinate = ADDRESS.fullmatch(node.get("r", ""))
            if coordinate and (column_index(coordinate[1]) > 512 or int(coordinate[2]) > 120_000):
                raise DocumentError("The workbook exceeds the supported worksheet dimensions.")
            formula = node.find(SHEET + "f")
            if formula is not None and BLOCKED_FORMULA.search(formula.text or ""):
                raise DocumentError("Workbooks with external data formulas are unsupported.")
        parent = node.getparent()
        if parent is not None and parent.tag == SHEET + "c":
            continue
        node.clear()
        if parent is not None:
            while node.getprevious() is not None:
                del parent[0]
