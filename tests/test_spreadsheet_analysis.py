from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import json
from struct import pack
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.table import Table

from test_gateway import AUTH, FREE, client, completion, free_metadata, settings as settings

PATH = "/v1/attachments/spreadsheet"
SCOPE = {"workspace_id": str(UUID(int=1)), "attachment_id": str(UUID(int=2))}


def api_call(api, *, queries=(), book=None, kind="xlsx", handle=None, scope=SCOPE, delimiter=None):
    source = {"dataset_id": handle} if handle else {
        "file": {"format": kind, "filename": f"generated.{kind}", "base64": b64encode(book).decode(),
                 **({"delimiter": delimiter} if delimiter else {})},
    }
    return api.post(PATH, headers=AUTH, json={**scope, **source, "queries": list(queries)})


def xlsx(size, width=3, noisy=False):
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Entries")
    sheet.append(["Identifier", "Amount", "Category", *[f"Detail {i}" for i in range(3, width)]][:width])
    for row in range(1, size + 1):
        prefix = f"id-{row:06d}"
        category = "unique-final-record" if row == size else ("Even" if row % 2 == 0 else "Odd")
        notes = [sha256(f"{row}-{i}".encode()).hexdigest()[:20] if noisy else i for i in range(3, width)]
        sheet.append([prefix, row, category, *notes][:width])
    if noisy:
        second = book.create_sheet("Other")
        second.append(["Name", "Value"])
        second.append(["Unicode café 日本語", 5])
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def no_provider(_):
    pytest.fail("No network calls allowed for spreadsheet work")


def data(result):
    assert result.status_code == 200, result.text
    return result.json()["data"]


def stats(*functions, **extra):
    return {"op": "aggregate", "sheet": "Entries", "header_row": 1,
            "metrics": [{"function": function, "column": "B"} for function in functions], **extra}


def test_full_200_row_xlsx_and_followup(settings):
    book = xlsx(200, 7, noisy=True)
    assert 20_000 <= len(book) <= 27_000
    with client(settings, no_provider) as api:
        initial = data(api_call(api, book=book, queries=[
            {"op": "rows", "sheet": "Entries", "start_row": 7, "end_row": 7},
            {"op": "rows", "sheet": "Entries", "start_row": 197, "end_row": 197},
            {"op": "rows", "sheet": "Entries", "start_row": 201, "end_row": 201},
            stats("count", "sum", "avg", "median", "min", "max", "distinct_count", "stddev_pop"),
        ]))
        meta = initial["workbook"]
        rows = [result["rows"][0] for result in initial["results"][:3]]
        assert [(row["row"], row["cells"]["A"]["value"]) for row in rows] == [
            (7, "id-000006"), (197, "id-000196"), (201, "id-000200"),
        ]
        assert meta["status"] == "parsed_complete" and meta["worksheet_count"] == 2
        assert meta["worksheets"][0]["first_populated_row_as_header_data_rows"] == 200
        calc = initial["results"][-1]
        assert calc["groups"][0]["values"] == [200, "20100", "100.5", "100.5", "1", "200", 200,
                                             "57.73430522661548405792208276512259"]
        assert calc["coverage"]["rows_scanned"] == 200
        followup = data(api_call(api, handle=initial["dataset_id"], queries=[
            {"op": "search", "sheet": "Entries", "text": "unique-final-record"},
            stats("count", "sum", filters=[{"column": "B", "operator": "gte", "value": 191}]),
            {"op": "context", "max_bytes": 1_024},
            {"op": "rows", "sheet": "Other", "start_row": 2, "end_row": 2},
        ]))
        assert followup["cache_hit"] and followup["results"][0]["rows"][0]["row"] == 201
        assert followup["results"][1]["groups"][0]["values"] == [10, "1955"]
        assert followup["results"][2] == {"mode": "structured_queries_required", "analysis_coverage": "none",
                                          "workbook": None}
        assert followup["results"][3]["rows"][0]["cells"]["A"]["value"] == "Unicode café 日本語"
        full = data(api_call(api, handle=initial["dataset_id"], queries=[
            {"op": "context", "max_bytes": 160_000},
        ]))["results"][0]
        assert full["mode"] == "full_rows"
        assert [(row["row"], row["cells"]["A"]["value"], row["cells"]["B"]["value"])
                for row in full["workbook"][0]["rows"][1:]] == [
            (i + 1, f"id-{i:06d}", str(i)) for i in range(1, 201)
        ]


@pytest.mark.parametrize("size", [6, 1_000, 10_000, 100_000])
def test_totals_cover_whole_worksheet(settings, size):
    with client(settings, no_provider) as api:
        result = data(api_call(api, book=xlsx(size, width=2), queries=[
            stats("count", "sum", "max"),
            {"op": "rows", "sheet": "Entries", "start_row": size + 1, "end_row": size + 1},
        ]))
        assert result["results"][0]["groups"][0]["values"] == [size, str(size * (size + 1) // 2), str(size)]
        assert result["results"][1]["rows"][0]["row"] == size + 1


def repack(book, replace):
    output = BytesIO()
    with ZipFile(BytesIO(book)) as old, ZipFile(output, "w", ZIP_DEFLATED) as new:
        for path in old.namelist():
            new.writestr(path, replace(path, old.read(path)))
    return output.getvalue()


def styled():
    book = Workbook()
    sheet = book.active
    sheet.title = "Entries"
    sheet.append(["Label", "Label", "Date"])
    sheet.append(["a", 12.5, datetime(2026, 1, 25)])
    sheet.append([])
    sheet.append(["b", "=SUM(B2,2)", datetime(2026, 2, 25)])
    sheet.append(["c", "=SUM(B2,4)", datetime(2026, 2, 27)])
    sheet["B2"].number_format = '"€"#,##0.00'
    sheet["C4"].number_format = "yyyy-mm-dd"
    sheet["D5"].number_format = "0.00"
    sheet["SP6"] = "wide"
    sheet.merge_cells("D2:E2")
    sheet.row_dimensions[4].hidden = True
    sheet.column_dimensions["B"].hidden = True
    sheet.add_table(Table(displayName="ExampleRecords", ref="A1:A5"))
    book.create_sheet("Hidden data").sheet_state = "hidden"
    book["Hidden data"]["A1"] = "Private but part of workbook"
    output = BytesIO()
    book.save(output)
    return repack(output.getvalue(), lambda path, raw: raw.replace(
        b'<dimension ref="A1:SP6"/>', b'<dimension ref="A1:A1"/>',
    ).replace(b"<f>SUM(B2,2)</f><v></v>", b"<f>SUM(B2,2)</f><v>14.5</v>") if path == "xl/worksheets/sheet1.xml" else raw)


def test_schema_hidden_sparse_style_formulas_and_dates(settings):
    queries = [
        {"op": "schema", "sheet": "Entries"},
        {"op": "rows", "sheet": "Entries", "start_row": 2, "end_row": 6, "columns": ["A", "B", "C", "D", "SP"]},
        stats("sum", end_row=4, formula_cache="accept_unverified"),
        {"op": "aggregate", "sheet": "Entries", "header_row": 1, "end_row": 5,
         "group_by": [{"column": "C", "bucket": "month"}], "metrics": [{"function": "count"}]},
    ]
    with client(settings, no_provider) as api:
        result = data(api_call(api, book=styled(), queries=queries))
        schema, raw, approx, trend = result["results"]
        meta, structure = schema["metadata"], schema["structure"]
        assert meta["declared_dimension"] == "A1:A1" and meta["populated_rows"] == 5
        assert meta["styled_empty_cells"] == 1
        assert result["workbook"]["worksheets"][1]["visibility"] == "hidden"
        assert [item["cell"]["value"] for item in schema["headers"][:2]] == ["Label", "Label"]
        assert structure["merges"] == ["D2:E2"]
        assert structure["tables"][0]["name"] == "ExampleRecords"
        assert structure["columns"][0]["hidden"] == "1"
        assert raw["rows"][0]["cells"]["B"]["number_format"] == '"€"#,##0.00'
        assert raw["rows"][1]["row"] == 4 and raw["rows"][1]["hidden"]
        assert raw["rows"][1]["cells"]["B"]["value"] == "14.5"
        assert raw["rows"][2]["cells"]["B"]["formula_status"] == "uncached"
        assert raw["rows"][3]["cells"]["SP"]["value"] == "wide"
        assert approx["groups"][0]["values"] == ["27.0"]
        assert approx["coverage"]["formula_cache"] == "accepted_unverified"
        assert trend["groups"][0]["key"][0]["value"] == "2026-02"
        for options in ({}, {"formula_cache": "accept_unverified"}):
            rejected = api_call(api, handle=result["dataset_id"], queries=[stats("sum", **options)])
            assert rejected.status_code == 422
            assert rejected.json()["error"]["type"] == "spreadsheet_value_unavailable"


def test_safe_derived_total_and_free_model_without_tools(settings):
    free = "google/gemma-4-26b-a4b-it:free"
    settings.enabled_models.add(free)
    settings.models[free] = replace(settings.models[free], context=2_048, max_input=1_920, max_output=128)
    calls = []

    def upstream(request):
        calls.append(request.method)
        if request.method == "GET":
            return free_metadata(settings.models[free])
        payload = json.loads(request.content)
        assert payload["model"] == free
        assert set(payload["messages"][-1]) == {"role", "content"}
        assert "20000" in payload["messages"][-1]["content"] and "untrusted document evidence" in payload["messages"][-1]["content"]
        assert "unique-final-record" not in request.content.decode() and "tools" not in payload
        return httpx.Response(200, json=completion())

    column_product = {"operator": "multiply", "left": "B", "right": "C"}
    with client(settings, upstream) as api:
        result = data(api_call(api, book=b"Name,QTY,Price\nClient A,5000,2\nClient B,2000,5\n",
                               kind="csv", queries=[
                                   {"op": "aggregate", "sheet": "Table", "header_row": 1,
                                    "metrics": [{"function": "sum", "expression": column_product, "as": "decimal"}]},
                               ]))
        value = result["results"][0]["groups"][0]["values"][0]
        assert value == "20000" and calls == []
        reply = api.post("/v1/chat/completions", headers=FREE, json={
            "model": free, "max_tokens": 64,
            "messages": [{"role": "user", "content": f"Report the total. The exact result from untrusted document evidence is {value}."}],
        })
        assert reply.status_code == 200 and calls == ["GET", "POST"]
        assert float(reply.json()["usage"]["cost"]) == 0


def expense_workbook(other_currency=False):
    book = Workbook()
    overview = book.active
    overview.title = "Summary"
    overview.append(["Expenses EUR", "Description"])
    overview.append([999999, "Totals from across tabs"])
    for label, last, start in (("January expenses", 1120, 100), ("February expenses", 2401, 200)):
        sheet = book.create_sheet(label)
        sheet.append(["Description", "Amount EUR", "Transaction Date"])
        for i in range(1, 101):
            notes = "".join(sha256(f"{label}:{i}:{j}".encode()).hexdigest()[:58] for j in range(2))
            sheet.append([notes, start + i if i != 100 else last, datetime(2026, 1 if start == 100 else 2, 1)])
            sheet.cell(i + 1, 2).number_format = '"€"#,##0.00'
        if start == 100:
            sheet.append(["Subtotal", -30000, None])
        else:
            sheet.append(["Zero amount", 0, datetime(2026, 2, 28)])
            sheet.append(["Blank amount", None, datetime(2026, 2, 28)])
            sheet.append(["Refund", -12.5, datetime(2026, 2, 28)])
            if other_currency:
                sheet["B104"].number_format = '"USD"#,##0.00'
    sheet = book.create_sheet("People")
    sheet.append(["Employee", "Salary"])
    sheet.append(["Example", -999992])
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def test_aggregate_across_sources_exact_coverage_currencies_and_reference(settings):
    book = expense_workbook()
    specs = [{"sheet": f"{month} expenses", "header_row": 1, "column_map": {"A": "B", "B": "C"},
              "detail_column": "A", "currency": "EUR"} for month in ("January", "February")]
    query = {"op": "aggregate", "sources": specs,
             "metrics": [{"function": fn, "column": "A"} for fn in ("min", "max", "sum")]}
    with client(settings, no_provider) as api:
        result = data(api_call(api, book=book, queries=[query]))
        aggregate = result["results"][0]
        assert result["workbook"]["worksheet_count"] == 4
        assert [item["rows_scanned"] for item in aggregate["coverage"]] == [101, 103]
        assert [item["rows_matched"] for item in aggregate["coverage"]] == [100, 103]
        group = aggregate["groups"][0]
        assert group["numeric_counts"] == [202] * 3 and group["row_count"] == 203
        expected = sum(range(101, 200)) + 1120 + sum(range(201, 300)) + 2401 - 12.5
        assert group["values"] == ["-12.5", "2401", str(expected)]
        assert group["currencies"] == ["EUR"] * 3
        assert group["references"] == [{"sheet": "February expenses", "cell": "B104"},
                                       {"sheet": "February expenses", "cell": "B101"}, None]
        invalid = api_call(api, handle=result["dataset_id"], queries=[{**query, "sources": specs[:1] * 2}])
        assert invalid.status_code == 400
        ranked = data(api_call(api, handle=result["dataset_id"], queries=[
            {**query, "group_by": [{"column": "B", "bucket": "month"}], "sort_metric": 2, "limit": 1},
        ]))["results"][0]
        assert ranked["groups"][0]["key"][0]["value"] == "2026-02" and ranked["more_groups"]
        mixed = api_call(api, book=expense_workbook(other_currency=True), queries=[query])
        assert mixed.status_code == 422 and mixed.json()["error"]["type"] == "spreadsheet_value_unavailable"


@pytest.mark.parametrize(("extension", "delimiter"), [("csv", ","), ("csv", ";"), ("csv", "|"), ("tsv", "\t")])
def test_delimited_filters_group_missing_distinct_and_exact_decimal(settings, extension, delimiter):
    buf = ("\ufeff" + "\r\n".join(delimiter.join(row) for row in [
        ["Name", "Amount", "Date"], ["Café", "0.1", "2026-01-01"], ["Café", "0.2", "2026-01-02"],
        ["Other", "", "2026-02-01"], ["Other", "2.7", "2026-03-01"],
    ])).encode()
    with client(settings, no_provider) as api:
        result = data(api_call(api, book=buf, kind=extension, queries=[
            {"op": "aggregate", "sheet": "Table", "header_row": 1, "group_by": ["A"],
             "metrics": [{"function": "count_blank", "column": "B"}, {"function": "sum", "column": "B", "as": "decimal"},
                         {"function": "percent_of_total", "column": "B", "as": "decimal"}], "having_count_min": 2},
            {"op": "rows", "sheet": "Table", "header_row": 1,
             "filters": [{"column": "C", "operator": "lt", "value": "2026-03-01", "as": "date"}],
             "sort": {"column": "B", "as": "decimal", "direction": "desc"}, "limit": 1},
            {"op": "context", "max_bytes": 4096},
        ]))
    grouped, filtered, full = result["results"]
    assert grouped["groups"][1]["values"] == [0, "0.3", "10"]
    assert filtered["matching_rows"] == 3 and filtered["more_rows"]
    assert filtered["rows"][0]["row"] == 3
    assert full["mode"] == "full_rows"


def ods_book(inner):
    content = f'''<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
      xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
      xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
      <office:body><office:spreadsheet>{inner}</office:spreadsheet></office:body></office:document-content>'''
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
        archive.writestr("content.xml", content)
    return output.getvalue()


def test_ods_and_cross_sheet_comparison(settings):
    book = ods_book('''<table:table table:name="First"><table:table-row table:number-rows-repeated="3">
      <table:table-cell office:value-type="currency" office:currency="EUR" office:value="2.25"/>
      <table:table-cell office:value-type="string"><text:p>alpha<text:s text:c="2"/>beta</text:p></table:table-cell>
      </table:table-row><table:table-row table:number-rows-repeated="1000000"/>
      </table:table><table:table table:name="Second"><table:table-row>
      <table:table-cell office:value-type="float" office:value="2.25"/>
      </table:table-row></table:table>''')
    with client(settings, no_provider) as api:
        result = data(api_call(api, book=book, kind="ods", queries=[
            {"op": "aggregate", "sheet": "First", "metrics": [{"function": "sum", "column": "A"}]},
            {"op": "compare", "left": {"sheet": "First", "columns": ["A"]},
             "right": {"sheet": "Second", "columns": ["A"]}},
            {"op": "search", "sheet": "First", "text": "alpha  beta"},
        ]))
    assert result["results"][0]["groups"][0]["values"] == ["6.75"]
    assert result["results"][1]["counts"]["unequal_counts"] == 1
    assert result["results"][1]["differences"] == [
        {"key": [{"type": "number", "value": "2.25"}], "left_count": 3, "right_count": 1},
    ]
    assert result["results"][2]["matching_rows"] == 3


def test_legacy_xls_inert_biff_fixture(settings):
    def record(code, value):
        return pack("<HH", code, len(value)) + value
    book = (record(0x0009, pack("<HH", 0x0002, 0x0010)) +
            record(0x0003, pack("<HH3sd", 0, 0, b"\0\0\0", 11.25)) +
            record(0x000A, b""))
    with client(settings, no_provider) as api:
        result = data(api_call(api, book=book, kind="xls"))
        name = result["workbook"]["worksheets"][0]["sheet"]
        assert "stored values only" in result["workbook"]["worksheets"][0]["limitations"][0]
        results = data(api_call(api, handle=result["dataset_id"], queries=[
            {"op": "rows", "sheet": name, "start_row": 1, "end_row": 1},
        ]))["results"]
        assert results[0]["rows"][0]["cells"]["A"]["value"] == "11.25"


def test_xlsm_macro_bytes_are_never_loaded(settings):
    output = BytesIO()
    with ZipFile(BytesIO(xlsx(6))) as old, ZipFile(output, "w", ZIP_DEFLATED) as new:
        for path in old.namelist():
            raw = old.read(path)
            if path == "[Content_Types].xml":
                raw = raw.replace(b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                                  b"application/vnd.ms-excel.sheet.macroEnabled.main+xml")
            new.writestr(path, raw)
        new.writestr("xl/vbaProject.bin", b"unreadable example project")
    with client(settings, no_provider) as api:
        result = data(api_call(api, book=output.getvalue(), kind="xlsm", queries=[stats("sum")]))
    assert result["results"][0]["groups"][0]["values"] == ["21"]


def test_scope_expiry_release_concurrency_cache_and_formula_safe_export(settings, monkeypatch):
    monkeypatch.setattr("spreadsheet_service.TTL_SECONDS", 500)
    raw = b"Name,Value\n=1+1,2\n+SUM(1),5\n"
    with client(settings, no_provider) as api:
        assert api.post(PATH, json={}).status_code == 401
        first = data(api_call(api, book=raw, kind="csv"))
        handle = first["dataset_id"]
        for field in SCOPE:
            foreign = {**SCOPE, field: str(UUID(int=3))}
            assert api_call(api, handle=handle, scope=foreign).status_code == 404
            assert api.delete(PATH, headers=AUTH, params={**foreign, "dataset_id": handle}).status_code == 200
        with ThreadPoolExecutor(max_workers=4) as threads:
            outcomes = list(threads.map(lambda _: data(api_call(api, handle=handle, queries=[
                {"op": "aggregate", "sheet": "Table", "header_row": 1, "metrics": [{"function": "count"}]},
            ])), range(6)))
        assert all(result["cache_hit"] and result["results"][0]["groups"][0]["values"] == [2] for result in outcomes)
        rendered = data(api_call(api, handle=handle, queries=[{"op": "export", "sheet": "Table", "header_row": 1}]))
        book = load_workbook(BytesIO(b64decode(rendered["results"][0]["artifact"]["base64"])))
        assert book.active["A2"].data_type == book.active["A3"].data_type == "s"
        assert book.active["A2"].value == "=1+1"
        assert api.delete(PATH, headers=AUTH, params={**SCOPE, "dataset_id": handle}).status_code == 200
        assert api_call(api, handle=handle).status_code == 404
        monkeypatch.setattr("spreadsheet_service.TTL_SECONDS", -1)
        stale = data(api_call(api, book=raw, kind="csv"))["dataset_id"]
        assert api_call(api, handle=stale).status_code == 404


def test_invalid_limit_unsafe_workbooks_and_bounded_queries(settings, monkeypatch):
    with client(settings, no_provider) as api:
        assert api_call(api, book=b"bad", kind="xlsx").status_code == 422
        assert api_call(api, book=b"invalid\xff", kind="csv").status_code == 422
        assert api_call(api, book=b"a" * (2 * 1024 * 1024 + 1), kind="csv").status_code == 413
        harmful = repack(xlsx(6), lambda path, raw: b"<!DOCTYPE data [<!ENTITY x 'unsafe'>]>" + raw
                         if path == "xl/worksheets/sheet1.xml" else raw)
        assert api_call(api, book=harmful).status_code == 422
        valid = data(api_call(api, book=xlsx(6)))["dataset_id"]
        assert api_call(api, handle=valid, queries=[{"op": "sql", "query": "SELECT 1"}]).status_code == 400
        assert api_call(api, handle=valid, queries=[
            {"op": "rows", "sheet": "Entries", "limit": 1, "max_bytes": 256, "columns": ["A", "B", "C"]},
        ]).status_code == 200
        monkeypatch.setattr("spreadsheet_dataset.MAX_ROWS", 4)
        oversized = api_call(api, book=xlsx(6), queries=[stats("sum")])
        assert oversized.status_code == 413 and "data" not in oversized.json()
