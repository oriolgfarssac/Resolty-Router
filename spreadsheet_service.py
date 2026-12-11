"""Backend-only spreadsheet worksets for stateless deployment instances."""

import base64
import binascii
import re
import secrets
from collections import OrderedDict
from pathlib import PurePath
from threading import Lock
from time import monotonic
from uuid import UUID

from anyio.from_thread import check_cancelled

from protocol import GatewayError, encode
from spreadsheet_dataset import Dataset, TRUST
from spreadsheet_ingest import (
    EXPANDED_BYTES, FILE_BYTES, FORMATS, MAX_CELLS, MAX_COLUMNS, MAX_ROWS, MAX_SHEETS,
    SpreadsheetError, SpreadsheetLimit, load_dataset,
    )
from spreadsheet_query import QUERY_BYTES, RESPONSE_BYTES, InvalidQuery, UnavailableValue, execute, object_fields

TTL_SECONDS = 180
TIMEOUT_SECONDS = 25
CACHE_BYTES = 48 * 1024 * 1024
CACHE_ENTRIES = 12
ENCODED_BYTES = 4 * ((FILE_BYTES + 2) // 3)
HANDLE = re.compile(r"[A-Za-z0-9_-]{32}")
MAX_QUERIES = 4
REQUEST_FIELDS = {"workspace_id", "attachment_id", "dataset_id", "file", "queries"}
LIMITS = {"formats": list(FORMATS), "file_bytes": FILE_BYTES, "expanded_archive_bytes": EXPANDED_BYTES,
          "aggregate_sources": True,
          "stored_rows": MAX_ROWS, "max_row_coordinate": MAX_ROWS, "stored_cells": MAX_CELLS,
          "max_column_coordinate": MAX_COLUMNS, "worksheets": MAX_SHEETS, "query_result_bytes": RESPONSE_BYTES,
          "queries_per_request": MAX_QUERIES, "dataset_cache_seconds": TTL_SECONDS, "concurrent_workers": 2,
          "timeout_seconds": TIMEOUT_SECONDS, "encoding": "base64"}


def deadline(start):
    def check():
        check_cancelled()
        if monotonic() - start > TIMEOUT_SECONDS:
            raise TimeoutError
    return check


def scope_key(workspace, attachment):
    try:
        if type(workspace) is str and type(attachment) is str and len(workspace) == len(attachment) == 36:
            return str(UUID(workspace)), str(UUID(attachment))
    except ValueError:
        pass
    raise InvalidQuery("Provide the App-authorized workspace and attachment UUIDs.")


def handle_id(value):
    if not isinstance(value, str) or not HANDLE.fullmatch(value):
        raise InvalidQuery("Invalid dataset identifier.")
    return value


class SpreadsheetCache:
    def __init__(self):
        self.lock = Lock()
        self.entries = OrderedDict()
        self.bytes = 0

    def _remove(self, handle):
        _, _, dataset = self.entries.pop(handle)
        self.bytes -= dataset.bytes

    def _expire(self):
        now = monotonic()
        for handle, (_, expires, _) in list(self.entries.items()):
            if expires <= now:
                self._remove(handle)

    def get(self, handle, scope):
        with self.lock:
            self._expire()
            entry = self.entries.get(handle)
            if entry is None or entry[0] != scope:
                raise GatewayError(404, "spreadsheet_dataset_unavailable",
                                   "Dataset unavailable. Reopen the authorized original attachment.")
            self.entries.move_to_end(handle)
            return entry[2]

    def put(self, scope, dataset):
        with self.lock:
            self._expire()
            handle = secrets.token_urlsafe(24)
            while len(self.entries) >= CACHE_ENTRIES or self.bytes + dataset.bytes > CACHE_BYTES:
                self._remove(next(iter(self.entries)))
            self.entries[handle] = (scope, monotonic() + TTL_SECONDS, dataset)
            self.bytes += dataset.bytes
            return handle

    def release(self, scope, handle):
        with self.lock:
            self._expire()
            entry = self.entries.get(handle)
            if entry is not None and entry[0] == scope:
                self._remove(handle)


def ingest(spec, check):
    object_fields(spec, {"format", "base64", "filename", "delimiter"}, {"format", "base64", "filename"})
    kind, text, filename = spec["format"], spec["base64"], spec["filename"]
    delimiter = spec.get("delimiter")
    if not isinstance(kind, str) or kind not in FORMATS:
        raise InvalidQuery("Choose a supported spreadsheet format.")
    if delimiter is not None and (kind not in {"csv", "tsv"} or delimiter not in (",", ";", "\t", "|")):
        raise InvalidQuery("Select a comma, semicolon, tab, or pipe delimiter for a delimited file.")
    if (not isinstance(filename, str) or not 1 <= len(filename) <= 255 or
            any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF or char in "/\\"
                for char in filename) or PurePath(filename).name != filename):
        raise InvalidQuery("Provide a filename without a path or control characters.")
    if not isinstance(text, str):
        raise InvalidQuery("Expected standard base64-encoded spreadsheet bytes.")
    if len(text) > ENCODED_BYTES:
        raise SpreadsheetLimit("Spreadsheet exceeds the 2 MiB file limit.")
    try:
        content = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        raise InvalidQuery("Expected standard base64-encoded spreadsheet bytes.") from None
    if not content:
        raise SpreadsheetError("The spreadsheet is empty.")
    if len(content) > FILE_BYTES:
        raise SpreadsheetLimit("Spreadsheet exceeds the 2 MiB file limit.")
    dataset = Dataset(kind, filename, len(content))
    load_dataset(kind, content, dataset, check, delimiter)
    return dataset


def spreadsheet_work(cache, body, started):
    check = deadline(started)
    check()
    scope = scope_key(body.get("workspace_id"), body.get("attachment_id"))
    queries = body.get("queries", [])
    if (not isinstance(queries, list) or len(queries) > MAX_QUERIES or len(encode(queries)) > QUERY_BYTES):
        raise InvalidQuery("Supply at most four spreadsheet queries, within 16 KiB combined.")
    if ("file" in body) == ("dataset_id" in body):
        raise InvalidQuery("Provide one authorized file or an existing dataset identifier.")
    if len(queries) > 1 and any(isinstance(query, dict) and query.get("op") == "export" for query in queries):
        raise InvalidQuery("Run an export by itself.")
    fresh = "file" in body
    handle = None if fresh else handle_id(body["dataset_id"])
    dataset = ingest(body["file"], check) if fresh else cache.get(handle, scope)
    results = [execute(dataset, query, check) for query in queries]
    check()
    result = {"status": "ready", "trust": TRUST, "workbook": dataset.metadata(), "results": results,
              "dataset_id": handle, "cache_hit": not fresh}
    if not any("artifact" in entry for entry in results) and len(encode(result)) + (32 if fresh else 0) > RESPONSE_BYTES:
        raise SpreadsheetLimit("Spreadsheet response exceeds the result budget. Request fewer rows, columns or queries.")
    if fresh:
        result["dataset_id"] = cache.put(scope, dataset)
    return result


def spreadsheet_error(exc):
    if isinstance(exc, TimeoutError):
        return GatewayError(503, "spreadsheet_timeout", "The spreadsheet operation exceeded the processing deadline.")
    if isinstance(exc, SpreadsheetLimit):
        return GatewayError(413, "spreadsheet_limit", str(exc))
    if isinstance(exc, InvalidQuery):
        return GatewayError(400, "invalid_spreadsheet_query", str(exc))
    if isinstance(exc, UnavailableValue):
        return GatewayError(422, "spreadsheet_value_unavailable", str(exc))
    return GatewayError(422, "invalid_spreadsheet", str(exc))
