# Spreadsheet analysis API

## What caused the six-row result

The production chat code called `POST /v1/attachments/inspect`, read its capped `items` preview, and applied a second byte limit when it assembled the prompt. For a wide worksheet, the available preview cells covered only a few rows. The inspection path counted further rows, but chat did not receive or have a way to query them. The previous workbook summary included a calculation tied to a specific column layout. It could not answer a different question about the same data. The Router now exposes a general worksheet query API independent of both preview limits.

The Router builds a sparse typed dataset with 1-based worksheet coordinates and indexed row ranges. ZIP-based readers validate package size and XML, then process worksheet rows incrementally. Legacy XLS uses xlrd on demand by worksheet. Queries scan the selected worksheet or range, apply validated operations, and return small results with coverage. For small files the App can request a complete row payload under a byte budget. Larger files use the same local dataset through queries. Provider-native files, client-side parsers, and a separate analytical database are unnecessary. [xlrd format support](https://pypi.org/project/xlrd/2.0.2/), [OpenDocument format](https://docs.oasis-open.org/office/OpenDocument/v1.4/part3-schema/OpenDocument-v1.4-os-part3-schema.pdf)

## Load and query

Use the existing Router backend bearer token. Call the API from the App server after verifying the current user's workspace, conversation, attachment ownership, and permission to process the file. The App derives both UUIDs from authorized records. A successful response is private and marked `no-store`. Keep dataset identifiers on the server.

`POST /v1/attachments/spreadsheet` accepts either `file` or `dataset_id`, plus up to four optional queries. For first use, substitute standard base64 of the original bytes with no data URL prefix.

```json
{
  "workspace_id": "00000000-0000-0000-0000-000000000001",
  "attachment_id": "00000000-0000-0000-0000-000000000002",
  "file": {"format": "xlsx", "filename": "orders.xlsx", "base64": "<encoded original>"},
  "queries": [{"op": "schema", "sheet": "Entries", "header_row": 1}]
}
```

Omit queries if worksheet names are unknown. Read them from `data.workbook.worksheets`, then use the returned workset for the next request.

```json
{
  "workspace_id": "00000000-0000-0000-0000-000000000001",
  "attachment_id": "00000000-0000-0000-0000-000000000002",
  "dataset_id": "<opaque identifier from first response>",
  "queries": [
    {"op": "aggregate", "sheet": "Entries", "header_row": 1, "metrics": [
      {"function": "count"}, {"function": "sum", "column": "B"}
    ]},
    {"op": "rows", "sheet": "Entries", "start_row": 197, "end_row": 197, "columns": ["A", "B"]}
  ]
}
```

Abbreviated response for the generated regression workbook:

```json
{
  "data": {
    "status": "ready",
    "trust": "untrusted_document_content",
    "dataset_id": "<opaque identifier>",
    "cache_hit": true,
    "workbook": {
      "filename": "orders.xlsx",
      "file_bytes": 23070,
      "status": "parsed_complete",
      "worksheet_count": 2,
      "worksheets": [{"sheet": "Entries", "populated_rows": 201, "first_populated_row_as_header_data_rows": 200}]
    },
    "results": [
      {
        "groups": [{"key": [], "row_count": 200, "values": [200, "20100"]}],
        "coverage": {"sheet": "Entries", "scope": "worksheet", "scan_status": "complete",
                     "excluded_header_row": 1, "rows_scanned": 200, "rows_matched": 200}
      },
      {
        "rows": [{"row": 197, "hidden": false, "style": null,
                  "cells": {"A": {"type": "text", "value": "id-000196"}, "B": {"type": "number", "value": "196"}}}],
        "matching_rows": 1,
        "more_rows": false,
        "coverage": {"sheet": "Entries", "scope": "range", "scan_status": "complete",
                     "start_row": 197, "end_row": 197, "rows_scanned": 1, "rows_matched": 1}
      }
    ]
  }
}
```

The workset is a process-local memory cache, with a fixed three-minute lifetime and bounded least-recently-used eviction. Recheck App authorization on every turn, even with a cache hit. On `404 spreadsheet_dataset_unavailable` after eviction, expiry, or another instance serving the request, load the original attachment from private App storage and retry the same queries with `file` once. The same 404 applies to a handle from a different workspace or attachment. Use `DELETE /v1/attachments/spreadsheet?workspace_id=…&attachment_id=…&dataset_id=…` for best-effort eviction on deletion or revocation. The App's durable attachment policy governs access. File bytes and result bodies stay out of Router logs and inference receipts. The Router stores no spreadsheet payload in its ledger or on disk.

## Operations and coverage

| `op` | Input and result |
| --- | --- |
| `schema` | Provide `sheet` and optionally `header_row`. Returns column letters, header cells, merged ranges, column definitions and table descriptors. Defaults to the first populated row. Use column letters even when labels repeat or are missing. |
| `rows` | Retrieve an inclusive physical row range, optionally select `columns`, apply `filters` and `sort`, and page with `offset` and `limit`. Missing selected cells are null. Entire unstored rows are gaps in the row coordinates. |
| `search` | Finds case-insensitive literal text in selected or all columns, including formula text. Returns matching row numbers and column letters. Supports the same paging, filter, and range options. |
| `aggregate` | Supply up to eight `metrics` and optionally up to four `group_by` columns, an inclusive range, and filters. Supports `sum`, `avg`, `median`, `min`, `max`, `count`, `distinct_count`, `count_blank`, `stddev_pop` and `percent_of_total`. |
| `compare` | Provide `left` and `right` sheet scopes with corresponding `columns`. Compares counts for each typed key across the selected scopes, returning total matching, missing, and differing keys and a bounded difference list. |
| `context` | Provide `max_bytes` after allowing for prompt, history, formatting, and output. Returns all stored rows with `mode: "full_rows"` if they fit. Otherwise returns `mode: "structured_queries_required"` and null workbook data. Receiving all rows establishes evidence availability, not that a model correctly calculated an aggregate. |
| `export` | Use a separate request with one export query. Takes sheet, range, columns, header row, and filters. Returns an XLSX artifact containing the matching values. Strings are stored as explicit text, including strings beginning with `=`, `+`, `-`, or `@`. Treat the artifact as private. |

`start_row` and `end_row` are inclusive, defaulting to 1 and 120,000. For all operations except `schema`, pass `header_row` explicitly to exclude it from matching and calculations. Export optionally includes that row as the projected header. Hidden content is included and labeled. Aggregates count populated matching rows. Use `count` without a column for row count or with a column for nonblank values. `count_blank` counts missing values in the matching rows, including missing cells between populated cells. Explicitly styled blank cells are preserved and counted separately in metadata. Actual populated cells are counted independently of the workbook's declared dimensions.

Filters are AND-connected. A filter has `column`, `operator` and usually `value`. Operators are `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `contains`, `blank`, and `not_blank`. Use `"as":"date"` for ISO date or timestamp comparisons and `"as":"decimal"` for strict decimal text. Sort takes `column`, optional `direction` (`asc` or `desc`), and optional `as`. A group field can specify `{"column":"C","bucket":"month"}` or `year`. For duplicate detection, group on the relevant columns using a count metric and `having_count_min: 2`. For ranking, set `sort_metric` to the zero-based metric index and `direction` to `asc` or `desc`.

Numeric values and calculations use decimal strings on the wire. Exact decimal sums stay exact within the input limits. Nonterminating averages, standard deviations, percentages and explicit division use 34 significant digits. Group percentages use the sum across every matching row before filtering the returned groups or paging. A numeric metric can replace its column with an explicit row calculation such as `{"function":"sum","expression":{"operator":"multiply","left":"B","right":"C"}}`. Only addition, subtraction, multiplication and division are permitted, to three levels, with column references as leaves. Missing inputs or division by zero return an error. This does not execute workbook formulas. Confirm the calculation definition before inferring which columns to multiply.

`parsed_complete` describes ingestion. Query coverage identifies the worksheet/range, excluded header, scanned and matched rows, and cache policy. `more_rows`, `more_groups`, and `more_differences` indicate bounded result listings. Display those distinctly from a partial scan. A failed operation returns an error with no truncated aggregate result.

When `spreadsheet_analysis.aggregate_sources` is true, an aggregate can take `sources` in place of its top-level sheet scope. Each source supplies a sheet or disjoint row range and a `column_map` from aggregate column letters to physical column letters. Optional `detail_column` excludes recognized total labels. A source may supply `currency` from a column header or `currency_column` from row data. Conflicting or mixed numeric currencies fail before a result is returned. Groups include metric references for extremes, currencies, and nonblank metric counts. Coverage is returned per source.

## Formats, limits, and errors

| Limit | Value |
| --- | --- |
| Supported formats | XLSX, XLSM, XLS, ODS, UTF-8 CSV, and UTF-8 TSV |
| Upload bytes | 2 MiB raw, about 2.67 MiB base64 before JSON, sent server-to-server |
| ZIP bounds | 48 MiB expanded total and at most 512 members. Individual metadata limits apply to shared strings (12 MiB), styles (1 MiB), and workbook/manifest XML (256 KiB) |
| Workbook bounds | 32 worksheets, 120,000 stored rows in total, row coordinate 120,000, column coordinate 512, 750,000 stored populated or styled cells, 32,767 characters per cell, and 40 MiB accounted parsed data |
| Structured results | Four queries of at most 16 KiB combined. 192,000 bytes for the normal result envelope, up to 500 displayed rows/groups/differences, 5,000 groups, and a sorted row window up to 2,000 |
| Export | Up to 5,000 matching data rows, 25,000 cells including header allowance, and 512 KiB output |
| Runtime | Two worker slots per process and a 25-second deadline including queue and upload read, with cooperative checks in parsing, traversal, and querying |
| Workset cache | At most 12 entries and 48 MiB accounted workset data per process. Handles expire after three minutes and are reaped on cache activity |

Use `GET /v1/attachments/limits` to discover mode availability and public limits. File, row, cell, deadline, and response limits apply independently. On `413 spreadsheet_limit`, narrow the request if only the result is too large, or split the workbook if ingestion itself exceeds its limits. On `422 invalid_spreadsheet`, show the parser message and allow reupload. On `422 spreadsheet_value_unavailable`, ask for recalculated data or use an explicit operation on known inputs. On `400 invalid_spreadsheet_query`, correct the tool call. On `503 spreadsheet_timeout`, offer a bounded retry for transient failures and a smaller workbook or narrower query if it repeats.

CSV uses delimiter detection or explicit `file.delimiter` (comma, semicolon, tab, or pipe). TSV defaults to tab. Delimited cells remain text, including leading zeroes, until a query explicitly opts into numeric or date coercion. Row numbers count logical records, including quoted multiline fields as one record. Formatting and formula semantics are unavailable in delimited text.

XLSX/XLSM and ODS expose saved formula values as `cached_unverified` or `uncached`. Numeric queries, filters, sorts and exports reject formula values by default. An explicit `"formula_cache":"accept_unverified"` permits saved values with a freshness warning. Uncached or error values still produce an error when used in calculations. Legacy XLS exposes stored values with an explicit sheet-level limitation because xlrd cannot distinguish cached formula results from other stored values. Some XLS/ODS metadata has reduced fidelity. Rendering original cell formatting, charts, interactive features, pivots, and macros is outside this API. ODS number format metadata identifies style and format class, while OOXML/XLS expose format codes when available. External relationships, active controls, embedded packages, and external workbook connections are rejected. VBA and embedded ODS scripts are never executed. Some encrypted or unusual workbook packages must be reopened and exported as a clean XLSX or CSV.

Cell text, headers, formulas, and sheet names are untrusted evidence. Keep them out of provider routing/classification and privileged instructions. Expand neither XML entities nor external relationships. No tool supports arbitrary code, SQL, paths, or URLs. The App must confirm both attachment access and the selected processor before including spreadsheet evidence in a model request. The deterministic endpoints make no outbound model calls and create no inference charges. Actual model turns use the ordinary quote, reservation, usage, and settlement path.

No new environment variables, storage buckets, or Supabase migrations are required for the Router. Deploy it with the [coordinated App integration](document-processing.md). Files larger than 2 MiB still require a separately authorized private storage transport.

## Local benchmark

Python 3.12 on Windows with generated XLSX data and FastAPI's in-process client. Rows are data rows, excluding one header. Most sizes use two populated columns. The 200-row regression uses seven columns and a second sheet. Each run measured raw upload and parse, an exact count/sum query, three repeated queries, two simultaneous queries over the same workset, and a fresh upload plus a mocked free-model response.

| Rows | File bytes | Upload + parse | Query | Repeat median | Two concurrent queries | Mocked end to end | Process peak | Prompt bytes |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 6 | 4,929 | 21 ms | 4 ms | 4 ms | 7 ms | 20 ms | 90 MiB | 65 |
| 200 | 23,070 | 137 ms | 7 ms | 6 ms | 13 ms | 97 ms | 84 MiB | 70 |
| 1,000 | 18,945 | 150 ms | 14 ms | 15 ms | 24 ms | 101 ms | 84 MiB | 72 |
| 10,000 | 142,717 | 906 ms | 109 ms | 117 ms | 255 ms | 1,078 ms | 89 MiB | 75 |
| 100,000 | 1,378,093 | 8,920 ms | 982 ms | 961 ms | 1,981 ms | 7,797 ms | 135 MiB | 78 |

Process peaks before upload were approximately 80–83 MiB. The table includes framework and test-process overhead. No live tokenization was measured. Mock responses report a constant 10 prompt tokens by design. Prompt bytes measure the forwarded evidence text and show how the prompt stays small as the workbook grows. Production latency and platform capacity need staging measurement.

```powershell
uv run --python 3.12 --no-project --with-requirements requirements-dev.txt -- python -m pytest -q
uv run --python 3.12 --no-project --with-requirements requirements-dev.txt -- python -c "import runpy; runpy.run_path('tests/benchmark_spreadsheets.py', run_name='__main__')" 100000
```
