"""Sparse, indexed workbook data, independent of previews and model contexts."""

from bisect import bisect_left
from functools import lru_cache

from openpyxl.utils.cell import get_column_letter

from protocol import encode, read_json
from spreadsheet_ingest import DATA_BYTES, MAX_CELLS, MAX_COLUMNS, MAX_ROWS, MAX_SHEETS, MAX_STRUCTURE, SpreadsheetLimit

TRUST = "untrusted_document_content"


@lru_cache(maxsize=MAX_COLUMNS)
def column_name(column):
    return get_column_letter(int(column))


def populated(cell):
    return cell["type"] != "blank" or "formula_status" in cell


class Dataset:
    def __init__(self, kind, filename, file_bytes):
        self.kind = kind
        self.filename = filename
        self.file_bytes = file_bytes
        self.bytes = 0
        self.cells = 0
        self.rows = 0
        self.sheets = {}

    def sheet(self, name, visibility):
        if len(self.sheets) >= MAX_SHEETS:
            raise SpreadsheetLimit("Workbook has more than 32 worksheets.")
        if not name or len(name) > 256 or name in self.sheets:
            raise SpreadsheetLimit("Unsupported or duplicate worksheet name.")
        sheet = Sheet(self, name, visibility)
        self.sheets[name] = sheet
        return sheet

    def metadata(self):
        return {"format": self.kind, "filename": self.filename, "file_bytes": self.file_bytes,
                "status": "parsed_complete", "trust": TRUST,
                "worksheet_count": len(self.sheets), "worksheets": [sheet.describe() for sheet in self.sheets.values()]}


class Sheet:
    def __init__(self, dataset, name, visibility):
        self.dataset = dataset
        self.name = name
        self.index = []
        self.records = []
        self.columns = set()
        self.row_count = self.cell_count = self.styled_empty_cells = 0
        self.formulas = {"cached_unverified": 0, "uncached": 0}
        self.metadata = {"sheet": name, "visibility": visibility}
        self.first = self.last = None
        self.structure_count = self.structure_size = 0

    def structure(self, kind, record):
        self.structure_count += 1
        self.structure_size += len(encode(record)) + 1
        if self.structure_count > MAX_STRUCTURE or self.structure_size > 256 * 1024:
            raise SpreadsheetLimit("Worksheet structural metadata exceeds the processing limit.")
        self.dataset.bytes += len(encode(record)) + 64
        if self.dataset.bytes > DATA_BYTES:
            raise SpreadsheetLimit("The parsed workbook exceeds the dataset size limit.")
        self.metadata.setdefault(kind, []).append(record)

    def add(self, row, cells, hidden=False, style=None):
        if not cells and not hidden and style is None:
            return
        if row > MAX_ROWS or self.dataset.rows >= MAX_ROWS:
            raise SpreadsheetLimit("Workbook exceeds 120,000 stored rows or the row coordinate limit.")
        if cells and max(cells) > MAX_COLUMNS:
            raise SpreadsheetLimit("Worksheet exceeds populated or styled column 512.")
        if self.dataset.cells + len(cells) > MAX_CELLS:
            raise SpreadsheetLimit("Workbook exceeds 750,000 populated or styled cells.")
        raw = encode([cells, hidden, style]).encode("ascii")
        # Account for the row index, list entries and the bytes object's overhead.
        self.dataset.bytes += len(raw) + 96
        if self.dataset.bytes > DATA_BYTES:
            raise SpreadsheetLimit("The parsed workbook exceeds the dataset size limit.")
        self.index.append(row)
        self.records.append(raw)
        self.dataset.cells += len(cells)
        self.dataset.rows += 1
        columns = {column for column, cell in cells.items() if populated(cell)}
        self.styled_empty_cells += len(cells) - len(columns)
        if columns:
            self.first = row if self.first is None else self.first
            self.last = row
            self.row_count += 1
            self.cell_count += len(columns)
            self.columns.update(columns)
        for cell in cells.values():
            if status := cell.get("formula_status"):
                self.formulas[status] += 1

    def rows(self, start=1, end=MAX_ROWS):
        first = bisect_left(self.index, start)
        last = bisect_left(self.index, end + 1, lo=first)
        for index in range(first, last):
            cells, hidden, style = read_json(self.records[index])
            yield self.index[index], cells, hidden, style

    def describe(self):
        return {key: value for key, value in self.metadata.items() if key not in {"columns", "merges", "tables"}} | {
            "populated_rows": self.row_count, "populated_columns": len(self.columns), "populated_cells": self.cell_count,
            "styled_empty_cells": self.styled_empty_cells, "first_populated_row": self.first, "last_populated_row": self.last,
            "first_populated_row_as_header_data_rows": max(0, self.row_count - 1), "formulas": self.formulas,
            "merge_count": len(self.metadata.get("merges", [])), "table_count": len(self.metadata.get("tables", [])),
            "column_definition_count": len(self.metadata.get("columns", [])),
            "stored_rows": len(self.index),
        }

    def row_view(self, row, cells, hidden, style, columns=None):
        return {"row": row, "hidden": hidden, "style": style,
                "cells": {column_name(col): cells.get(str(col)) for col in columns} if columns else
                {column_name(col): value for col, value in cells.items()}}
