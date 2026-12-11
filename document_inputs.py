"""Read authorized documents using the supported format libraries."""

import re
from io import BytesIO
from time import monotonic
from zipfile import ZipFile

from docx import Document
from docx.table import Table
from lxml import etree
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pypdf import PdfReader
from pypdf._configuration import apply_configuration

from protocol import encode

DOCUMENT_FORMATS = ("pdf", "docx", "pptx")
MAX_PARTS = 240
MAX_RECORDS = 12_000
SCANNED_BYTES = 4 * 1024 * 1024
EVIDENCE_BYTES = 24_000
TEXT_CHUNK = 1_600
PDF_STREAM_BYTES = 2 * 1024 * 1024
PDF_TOTAL_STREAM_BYTES = 12 * 1024 * 1024
PDF_LIMITS = {
    "maximum_declared_stream_length": PDF_STREAM_BYTES,
    "array_based_stream_maximum_output_length": PDF_STREAM_BYTES,
    "lzw_maximum_output_length": PDF_STREAM_BYTES,
    "run_length_maximum_output_length": PDF_STREAM_BYTES,
    "zlib_maximum_output_length": PDF_STREAM_BYTES,
    "brotli_maximum_output_length": PDF_STREAM_BYTES,
    "stream_decoding_work_maximum_length": PDF_STREAM_BYTES * 3,
    "stream_parsing_work_maximum_count": 150_000,
    "page_tree_maximum_entries": MAX_PARTS * 4,
    "page_tree_maximum_page_entries": MAX_PARTS * 180,
    "jbig2dec_binary": None,
}
WORDS = re.compile(r"[^\W\d_][\w-]{2,}|\d{2,}", re.UNICODE)
STOPWORDS = {"about", "does", "from", "help", "please", "tell", "that", "the", "this", "what", "with", "you",
             "find", "would", "could", "show", "slide", "page", "document", "archivo", "cuál", "del", "las",
             "los", "para", "que", "qué", "una", "donde", "where"}
PART_TARGET = re.compile(r"\b(?:pages?|slides?|blocks?|p[aá]ginas?|diapositivas?|section|secci[oó]n)\s+(\d{1,3})\b", re.I)
LAST_TARGET = re.compile(r"\b(?:last|final|[úu]ltim[oa])\s+(?:page|slide|section|p[aá]gina|diapositiva|secci[oó]n)\b", re.I)


class DocumentInputError(ValueError):
    pass


def deadline(seconds=7):
    expires = monotonic() + seconds

    def check():
        if monotonic() > expires:
            raise TimeoutError

    return check


def pdf_reader(source):
    reader = PdfReader(source, strict=True)
    if reader.is_encrypted:
        raise DocumentInputError("Password-protected PDFs require an unlocked copy.")
    if not 1 <= len(reader.pages) <= MAX_PARTS:
        raise DocumentInputError("The PDF must have between 1 and 240 pages.")
    return reader


def pdf_items(content, check):
    with apply_configuration(**PDF_LIMITS), BytesIO(content) as source:
        reader = pdf_reader(source)
        decoded = 0
        for index, page in enumerate(reader.pages, 1):
            check()
            stream = page.get_contents()
            if stream is not None:
                decoded += len(stream.get_data())
                if decoded > PDF_TOTAL_STREAM_BYTES:
                    raise DocumentInputError("Expanded PDF page contents exceed the document processing limit.")
            resources = page.get("/Resources", {})
            resources = resources.get_object() if hasattr(resources, "get_object") else resources
            xobjects = resources.get("/XObject", {})
            xobjects = xobjects.get_object() if hasattr(xobjects, "get_object") else xobjects
            text = page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False,
                                     layout_mode_strip_rotated=False).strip() if stream is not None else ""
            yield {"page": index, "kind": "page", "text": text, "visual": bool(xobjects), "no_text": not text}


def word_blocks(container, scope="body"):
    for index, block in enumerate(container.iter_inner_content(), 1):
        if isinstance(block, Table):
            for row, cells in enumerate(block.rows, 1):
                yield {"section": scope, "block": index, "kind": "table", "row": row,
                       "values": [cell.text for cell in cells.cells]}
        else:
            images = len(list(block._p.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}drawing")))
            if block.text or images:
                yield {"section": scope, "block": index, "kind": "paragraph", "text": block.text,
                       "style": block.style.name, **({"visual": True, "images": images} if images else {})}


def word_items(content, check):
    doc = Document(BytesIO(content))
    for item in word_blocks(doc):
        check()
        yield item
    for index, section in enumerate(doc.sections, 1):
        check()
        # Accessing a linked header would synthesize new OOXML on a sparse document.
        for name in ("header", "first_page_header", "even_page_header", "footer", "first_page_footer", "even_page_footer"):
            part = getattr(section, name)
            if not part.is_linked_to_previous:
                yield from word_blocks(part, f"section {index} {name}")
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with ZipFile(BytesIO(content)) as archive:
        for part in ("footnotes", "endnotes"):
            path = "word/" + part + ".xml"
            if path not in archive.namelist():
                continue
            root = etree.fromstring(archive.read(path), parser=etree.XMLParser(
                resolve_entities=False, load_dtd=False, no_network=True,
            ))
            for note in root:
                check()
                if note.get(namespace + "type"):
                    continue
                yield {"section": part, "kind": "note", "note": note.get(namespace + "id"),
                       "text": "\n".join("".join(item.text or "" for item in paragraph.iter(namespace + "t"))
                                         for paragraph in note.iter(namespace + "p"))}


def all_shapes(shapes):
    for shape in shapes:
        yield shape
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from all_shapes(shape.shapes)


def slides_items(content, check):
    slides = Presentation(BytesIO(content)).slides
    if len(slides) > MAX_PARTS:
        raise DocumentInputError("The presentation exceeds 240 slides.")
    for index, slide in enumerate(slides, 1):
        check()
        title = slide.shapes.title
        yield {"slide": index, "kind": "slide", "title": title.text if title is not None else ""}
        for shape_number, shape in enumerate(all_shapes(slide.shapes), 1):
            check()
            location = {"slide": index, "shape": shape_number}
            if shape.has_text_frame and shape.text:
                yield {**location, "kind": "text", "text": shape.text}
            if shape.has_table:
                for row_index, row in enumerate(shape.table.rows, 1):
                    yield {**location, "kind": "table", "row": row_index, "values": [cell.text for cell in row.cells]}
            if shape.has_chart:
                chart = shape.chart
                for plot_index, plot in enumerate(chart.plots, 1):
                    categories = getattr(plot, "categories", ())
                    count = len(categories)
                    for series in plot.series:
                        values = getattr(series, "values", None)
                        if values is None:
                            yield {**location, "kind": "chart", "visual": True, "series": series.name,
                                   "limitation": "No cached values were available for the chart series."}
                            continue
                        for point, value in enumerate(values):
                            yield {**location, "kind": "chart", "plot": plot_index, "series": series.name,
                                   "point": point + 1, "category": categories[point].label if point < count else None,
                                   "value": str(value) if value is not None else None}
            if shape.shape_type in {MSO_SHAPE_TYPE.PICTURE, MSO_SHAPE_TYPE.LINKED_PICTURE}:
                yield {**location, "kind": "image", "visual": True, "name": shape.name}
        if slide.has_notes_slide:
            frame = slide.notes_slide.notes_text_frame
            if frame is not None and frame.text.strip():
                yield {"slide": index, "kind": "notes", "text": frame.text}


def document_items(kind, content, check):
    return {"pdf": pdf_items, "docx": word_items, "pptx": slides_items}[kind](content, check)


def part_number(item):
    return item.get("page") or item.get("slide") or (item.get("block") if item.get("section") == "body" else None)


def chunk_text(item):
    text = item.get("text", "")
    if len(text) <= TEXT_CHUNK:
        yield item
        return
    for index in range(0, len(text), TEXT_CHUNK):
        yield {**item, "text": text[index:index + TEXT_CHUNK], "chunk": index // TEXT_CHUNK + 1}


def evidence(kind, content, view, check):
    collected = []
    scanned = 0
    visual, unreadable, known = set(), set(), set()
    for entry in document_items(kind, content, check):
        unit = part_number(entry)
        if unit is not None:
            known.add(unit)
            if entry.get("visual"):
                visual.add(unit)
            if entry.get("no_text"):
                unreadable.add(unit)
        for item in chunk_text(entry):
            size = len(encode(item)) + 1
            scanned += size
            if scanned > SCANNED_BYTES or len(collected) >= MAX_RECORDS:
                raise DocumentInputError("Document evidence exceeds the processing limit. Use a smaller document.")
            collected.append((item, size))
    target = view.get("part")
    question = view.get("query", "")
    lower_bound = None
    if not target:
        explicit = PART_TARGET.search(question)
        if explicit:
            target = int(explicit[1])
        elif LAST_TARGET.search(question) and known:
            if kind == "docx":
                headings = [part_number(item) for item, _ in collected if part_number(item) and
                            str(item.get("style", "")).casefold().startswith("heading")]
                if headings:
                    lower_bound = headings[-1]
            else:
                target = max(known)
    if target and target not in known:
        raise DocumentInputError("The requested page, slide or block was not found.")
    relevant = [index for index, (item, _) in enumerate(collected) if
                (not target or part_number(item) == target) and (lower_bound is None or (part_number(item) or 0) >= lower_bound)]
    budget = view["max_bytes"]
    returned = relevant
    if len(relevant) > 200 or sum(collected[index][1] for index in relevant) + 2 > budget:
        terms = set(WORDS.findall(question.casefold())) - STOPWORDS

        def rank(index):
            item, _ = collected[index]
            haystack = " ".join(str(item.get(key, "")) for key in ("text", "title", "style", "values", "category", "series"))
            matches = len(terms.intersection(WORDS.findall(haystack.casefold())))
            # Keep opening and closing evidence reachable even without a lexical match.
            anchor = index in {relevant[0], relevant[-1]}
            return -matches, not anchor, index

        returned = []
        size = 2
        for index in sorted(relevant, key=rank):
            if not len(returned) % 256:
                check()
            if len(returned) == 200:
                break
            length = collected[index][1]
            if size + length <= budget:
                returned.append(index)
                size += length
        returned.sort()
    if relevant and not returned:
        raise DocumentInputError("No matching document record fits the evidence budget.")
    selection = "selected" if len(returned) < len(relevant) else "part" if target or lower_bound else "complete"
    return {"items": [collected[index][0] for index in returned],
            "truncated": selection != "complete",
            "coverage": {"selection": selection, "part": target or lower_bound, "units_scanned": len(known),
                         "records_scanned": len(collected), "records_in_scope": len(relevant), "records_returned": len(returned),
                         "visual_units": sorted(visual), "unreadable_units": sorted(unreadable)}}
