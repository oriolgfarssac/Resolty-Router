"""Reproduce synthetic cold-reader timings with Python 3.12 and no model calls."""

import json
import statistics
import sys
from io import BytesIO
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).parent))

from document_edits import transform
from office_inputs import inspect_office
from test_document_workflows import fixture_pdf, fixture_slides, fixture_word, fixture_xlsx


def measure(operation):
    elapsed = []
    for _ in range(5):
        begin = perf_counter()
        result = operation()
        elapsed.append(1000 * (perf_counter() - begin))
    return result, round(statistics.median(elapsed), 1)


def comparison():
    cases = [
        ("pdf", fixture_pdf(), "What is the cancellation notice on the final page?", "47 days",
         {"op": "remove_pages", "pages": [3, 4]}),
        ("docx", fixture_word(), "What fee does the agreement specify?", "317.28",
         {"op": "replace_text", "find": "Replace budget label", "replace": "Updated June budget"}),
        ("pptx", fixture_slides(), "What are the speaker notes on the final slide?", "prepare 47 invoices",
         {"op": "replace_text", "find": "Replace budget label", "replace": "Updated June budget", "slide": 15}),
    ]
    for kind, blob, question, target, operation in cases:
        legacy_hit, old_ms = None, None
        if kind != "pdf":
            # The deployed App limits the wire preview again to a 5,000-byte prefix.
            legacy, old_ms = measure(lambda: inspect_office(kind, blob))
            limited, size = [], 0
            for item in legacy["items"]:
                size += len(json.dumps(item, separators=(",", ":"), ensure_ascii=False).encode()) + 1
                if size > 5_000:
                    break
                limited.append(item)
            legacy_hit = target in str(limited)
        new, new_ms = measure(lambda: inspect_office(kind, blob, {"query": question, "max_bytes": 6_000}))
        edit, edit_ms = measure(lambda: transform(kind, blob, operation))
        assert target in str(new["items"])
        print(json.dumps({"format": kind, "input_bytes": len(blob), "prefix_ms": old_ms, "prefix_hit": legacy_hit,
                          "evidence_ms": new_ms, "records_scanned": new["coverage"]["records_scanned"],
                          "evidence_bytes": len(json.dumps(new["items"], separators=(",", ":")).encode()),
                          "edit_ms": edit_ms, "output_bytes": edit["artifact"]["size"]}))
    edited, ms = measure(lambda: transform("xlsx", fixture_xlsx(),
                         {"op": "scale_range", "sheet": "Sales", "range": "A1:A2", "factor": "1.1"}))
    print(json.dumps({"format": "xlsx", "fixture_plus_edit_ms": ms, "output_bytes": edited["artifact"]["size"]}))
    if "--pdfplumber" in sys.argv:
        import pdfplumber

        blob = cases[0][1]

        def alternative():
            with pdfplumber.open(BytesIO(blob)) as pdf:
                return [p.extract_text(layout=True) for p in pdf.pages]

        output, ms = measure(alternative)
        assert cases[0][3] in output[-1]
        print(json.dumps({"candidate": "pdfplumber", "pages": len(output), "text_layout_ms": ms}))


if __name__ == "__main__":
    comparison()
