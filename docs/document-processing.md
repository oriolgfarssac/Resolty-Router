# Resolty document processing

## What changed

The old chat sent a prefix of Office inspection records up to 5,000 bytes. It gave the model no way to reach a late paragraph, table, or slide after that prefix. PDF analysis depended on native provider file input. Spreadsheet chat now has a separate exhaustive query path. A workbook calculation can scan multiple relevant worksheet ranges with consistent currencies, skip clearly labeled subtotals, and cite the physical cell for a minimum or maximum. The App keeps the scoped, original attachment in private storage and sends evidence through its existing selected-processor quote and inference path.

The Router now uses a single set of format readers. The legacy inspection response remains available for older clients and upload checks. The current App requests structured evidence in the same inspection endpoint. It supplies a bounded budget and the user’s question. The Router scans the supported contents and returns full, targeted, or selected evidence with coverage and page, slide, or block references. The App can compare evidence from multiple authorized attachments, including one small workbook paired with other documents.

The App also recognizes bounded edit commands and calls the Router on the authorized original. It saves the verified copy as a private downloadable attachment in the same transcript. Local queries and edits create no inference usage or wallet reservation. Dialogs remain for confirmation of material holds or when private information could be disclosed through public research. The duplicate route refresh during the active response was removed.

## Open-source selection

| Candidate | Decision and reason |
| --- | --- |
| pypdf, BSD-3-Clause | Moved the existing pinned test dependency into the Router runtime. It provides layout-preserving text, page references, page selection, bounded decoding, and PDF writing without a native executable or model download. It cannot perform OCR by itself. [pypdf documentation](https://pypdf.readthedocs.io/en/6.21.4/user/extract-text.html), [license](https://github.com/py-pdf/pypdf/blob/main/LICENSE) |
| pdfplumber, MIT | Benchmarked in an isolated test environment. It offers better semantic table tooling and detailed positioning. On the synthetic PDF it took 1.1 seconds to extract layout text, compared with about 80 ms for the selected end-to-end reader. It adds PDFium and pdfminer dependencies. Its table improvements could justify reevaluation against an invoice corpus. [pdfplumber](https://github.com/jsvine/pdfplumber) |
| Docling and Docling.rs | Candidates for difficult PDF layouts, table structure, and local OCR. Their pipeline and model-weight licenses need to be evaluated together with bundle size, cold starts, memory, and production accuracy. They were reviewed from upstream documentation. [Docling](https://github.com/docling-project/docling), [Docling.rs models](https://github.com/docling-project/docling.rs/blob/master/docs/MODELS.md) |
| MarkItDown, MIT | Useful for text-oriented Markdown conversion. The conversion does not replace typed workbook analysis or fidelity-preserving edits. Its optional OCR integration uses a vision model. [MarkItDown](https://github.com/microsoft/markitdown) |
| python-docx, python-pptx, and openpyxl, MIT | Retained the existing libraries. Word and PowerPoint now expose ordered blocks, tables, available notes, and cached chart data through direct library APIs. Edits use original runs or cells and reopen the saved copy. XLSX ingestion keeps the existing sparse worksheet format and exact decimal operations. [python-docx](https://github.com/python-openxml/python-docx), [python-pptx](https://github.com/scanny/python-pptx), [openpyxl](https://openpyxl.readthedocs.io/en/stable/) |
| DuckDB and pandas | Good tabular engines. The bounded spreadsheet query path already scans 100,000 rows and preserves cell coordinates, formatting, and formula-cache evidence. DuckDB's Excel extension is narrower than the formats currently supported and can stop at an inferred blank row unless a range is provided. Neither engine replaces the workbook editing library. [DuckDB Excel extension](https://duckdb.org/docs/current/core_extensions/excel), [pandas Excel support](https://pandas.pydata.org/docs/reference/api/pandas.read_excel.html) |
| Excel MCP Server, MCP Server Spreadsheet, Agent Spreadsheet | Reviewed their structured formats, formula and edit abilities, and execution boundaries. Direct library calls plus the existing App-owned tool and attachment permissions keep the shipped surface smaller. Formula-recalculation claims and workbook fidelity would need independent fixtures before adopting a replacement. [Excel MCP Server](https://github.com/haris-musa/excel-mcp-server), [MCP Server Spreadsheet](https://github.com/marekrost/mcp-server-spreadsheet), [Agent Spreadsheet](https://github.com/PSU3D0/agent-spreadsheet) |
| OfficeCLI, LibreOffice, and Tesseract | Considered for larger formatting-preserving edits, page rendering, recalculation, conversion, and OCR. These require native programs or model data and a separately verified runtime sandbox. The shipped Router uses no external process or new service. [OfficeCLI](https://github.com/biochemi/officecli), [LibreOffice](https://github.com/LibreOffice/core), [Tesseract](https://github.com/tesseract-ocr/tesseract) |
| ReportLab, BSD | Retained for generating PDFs from validated tool arguments. Existing validated Word, PowerPoint, XLSX, and CSV renderers also remain in use. Editing an original and generating a new file have separate contracts. [ReportLab open source](https://www.reportlab.com/opensource/) |

## App-to-Router contract

All document requests use the existing server-only Router token. The App checks the current user's workspace, conversation, and attachment scope before loading the original bytes. The local operations make no network or inference calls. They accept neither storage URLs nor filesystem paths.

`GET /v1/attachments/limits` advertises `document_evidence.formats`, `file_bytes`, `max_bytes`, and `edits`. Old clients can continue using the existing limits and inspection shape.

```json
{
  "format": "pdf",
  "base64": "<authorized original>",
  "view": {"query": "What is the cancellation notice on the final page?", "max_bytes": 6000}
}
```

Send that body to `POST /v1/attachments/inspect`. An explicit `view.part` selects a physical page, slide, or Word body block. Evidence items retain their provenance. The response includes the number of records scanned, considered and returned, plus visual and text-unreadable units. Coverage `complete` means all records that the local reader can extract were returned. `part` identifies a targeted part, and `selected` identifies evidence within a larger scan. Coverage describes what was available for reasoning. Model prompts and App messages must preserve that distinction.

```json
{
  "format": "pdf",
  "base64": "<authorized original>",
  "operation": {"op": "remove_pages", "pages": [3, 4]}
}
```

Send that body to `POST /v1/attachments/transform`. A successful response contains `data.artifact` with `name`, `mime`, `size`, and `base64`, plus `data.change`. Supported edits:

- PDF `select_pages` and `remove_pages` using distinct, physical 1-based page numbers. Selection can reorder pages. Interactive forms, embedded files, and active PDF actions are refused. Outlines and document-level interactive features are outside this page-copy operation.
- DOCX and PPTX `replace_text` using `find` and `replace`. Set `all` for repeated matches. PPTX can specify `slide`. The match must be contained in a single existing formatted run. Word body text and table cells and PowerPoint slide text and table cells are supported.
- XLSX `scale_range` using `sheet`, `range`, and a decimal string `factor`. It changes numeric cells, preserves unrelated cells and styles, and marks formulas for recalculation when the workbook opens. Router-side workbook recalculation is unavailable. XLSM, XLS, ODS, CSV, and TSV keep their existing analytical support.

Evidence and edit uploads cap at 1 MiB raw, separate from the 2 MiB spreadsheet query endpoint. PDF evidence caps at 240 pages, uses per-stream decompression bounds and a 12 MiB aggregate page-content limit, and marks scan or visual cases for an authorized native PDF processor. Word and PowerPoint validate active content and archive limits. Supported chart workbooks count toward the outer archive’s expanded budget. Local document evidence caps scanning at 12,000 records and 4 MiB serialized scan data. Normal views return at most 24,000 bytes of evidence items. Edits return at most 1 MiB and reopen the result before delivery. XLSX edits cap the selected area at 5,000 cells. Limits use the existing per-process worker capacity and bounded deadlines.

## Verification and rollout

The generated 24 KB expense workbook contains four sheets and 203 matching expense records across January and February. It returns a minimum of `-12.5 EUR` at `February expenses!B104` and a follow-up maximum of `2401 EUR` at `February expenses!B101`. The summary and salary tabs were excluded, along with a labeled subtotal. A mixed-currency fixture was rejected. Existing workbook tests cover 200 and 100,000 rows, formulas, missing values, multiple worksheet layouts, and structured queries for a text-only model.

Local medians over five runs on Python 3.12 and synthetic data:

| Format | Evidence after old prefix | New evidence extraction | Returned evidence | Targeted edit |
| --- | --- | ---: | ---: | ---: |
| 20-page PDF | Native provider path only | 80 ms | 2,291 bytes | 6 ms |
| Word agreement | Late fee missing | 158 ms | 5,895 bytes | 64 ms |
| 15-slide PowerPoint | Final notes missing | 16 ms | 486 bytes | 27 ms |
| XLSX | Query path retained | See spreadsheet benchmarks | Exact result and source | 21 ms including fixture creation |

The legacy timings in the benchmark use the current readers through the compatibility preview contract and the old App prefix budget. The PDF candidate benchmark measured layout extraction on the same PDF. These are local synthetic timings. Provider token counts, browser interaction latency, live OCR, and production memory were not measured. Run `tests/benchmark_documents.py` from the Router environment for reproduction.

Release both repos together. Stage the Router, verify the authenticated capabilities and local document responses, then apply the App database migration `20261211140000_chat_local_document_edits.sql` after the spreadsheet workset migration. Stage the App and verify reading, edits, private download, follow-up, and cancellation in the browser. Confirm selected processors and actual costs on separately authorized model calls. The Router needs no environment variable, schema, external download, or worker change. Standard Vercel function body limits still apply. [Vercel Python runtime](https://vercel.com/docs/functions/runtimes/python), [Vercel limits](https://vercel.com/docs/functions/limitations)

Scanned PDFs need an approved PDF-capable route. Local OCR, semantic PDF table reconstruction, full Office-to-PDF conversion, unrestricted layout-preserving rewrites, and exhaustive comparisons across multiple workbooks remain open. Large mixed-file prompts that exceed the evidence budget are declined. Existing generator and billing paths remain responsible for actual inference and its settlement.
