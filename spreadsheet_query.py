"""A declarative query surface. No SQL, regular expressions, or executable cells."""

import base64
import heapq
import operator
import re
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from io import BytesIO
from itertools import islice

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils.cell import column_index_from_string

from protocol import encode
from spreadsheet_dataset import column_name
from spreadsheet_ingest import MAX_COLUMNS, MAX_ROWS, SpreadsheetError, SpreadsheetLimit, number

RESPONSE_BYTES = 192_000
QUERY_BYTES = 16_384
ROW_LIMIT = 500
GROUP_LIMIT = 5_000
EXPORT_ROWS = 5_000
EXPORT_CELLS = 25_000
EXPORT_BYTES = 512 * 1024
COL = re.compile(r"[A-Z]{1,3}")
OPERATORS = {"eq": operator.eq, "ne": operator.ne, "gt": operator.gt, "gte": operator.ge,
             "lt": operator.lt, "lte": operator.le}
NUMERIC = {"sum", "avg", "median", "min", "max", "stddev_pop", "percent_of_total"}
METRICS = NUMERIC | {"count", "count_blank", "distinct_count"}
COMMON = {"op", "sheet", "start_row", "end_row", "header_row", "filters", "formula_cache"}
DETAIL_LABEL = re.compile(r"(?:grand\s+total|sub[ -]?total|(?:monthly |yearly )?total|totals?|total general|"
                          r"totales?|subtotales?|total parcial)(?:\s*[:=])?", re.I)
CURRENCY = re.compile(r"(?<![A-Z])(?:EUR|USD|GBP|CAD|AUD|CHF|JPY|CNY|INR|MXN|BRL)(?![A-Z])", re.I)


class InvalidQuery(SpreadsheetError):
    pass


class UnavailableValue(SpreadsheetError):
    pass


def object_fields(data, allowed, required=()):
    if not isinstance(data, dict) or data.keys() - allowed or not set(required) <= data.keys():
        raise InvalidQuery("Query includes invalid or missing fields.")
    return data


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise InvalidQuery(f"Expected an integer from {low:,} to {high:,}.")
    return value


def choices(value, allowed):
    if not isinstance(value, str) or value not in allowed:
        raise InvalidQuery("Unsupported spreadsheet query option.")
    return value


def limited_list(value, limit, minimum=0):
    if not isinstance(value, list) or not minimum <= len(value) <= limit:
        raise InvalidQuery(f"Expected between {minimum} and {limit} list entries.")
    return value


def column(value):
    if not isinstance(value, str) or not COL.fullmatch(value):
        raise InvalidQuery("Use an Excel column letter such as A or AA.")
    return str(integer(column_index_from_string(value), 1, MAX_COLUMNS))


def sheet_for(dataset, name):
    if not isinstance(name, str) or name not in dataset.sheets:
        raise InvalidQuery("Choose a worksheet returned by workbook metadata.")
    return dataset.sheets[name]


def read_cell(cell, allow_cache):
    if not cell:
        return "blank", None
    status = cell.get("formula_status")
    if status == "uncached" or status and not allow_cache:
        raise UnavailableValue("A referenced formula has no accepted cached result. Recalculate and save the workbook, or explicitly accept saved values.")
    if cell["type"] == "error":
        raise UnavailableValue("A referenced cell contains a spreadsheet error. Correct it or explicitly exclude the affected range.")
    return cell["type"], cell["value"]


def decimal(raw):
    try:
        return Decimal(number(str(raw)))
    except SpreadsheetError:
        raise InvalidQuery("Expected a bounded decimal value.") from None


def date_value(value):
    if not isinstance(value, str) or len(value) > 40:
        raise InvalidQuery("Expected an ISO date or timestamp.")
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
    except (ValueError, OverflowError):
        raise InvalidQuery("Expected an ISO date or timestamp.") from None


def typed(cell, mode, allow_cache):
    kind, value = read_cell(cell, allow_cache)
    if value is None:
        return None
    if mode == "decimal":
        if kind in {"number", "text"}:
            try:
                return decimal(value)
            except InvalidQuery:
                pass
        raise UnavailableValue("A referenced value is not a decimal. Filter or select the intended data range.")
    if mode == "date":
        if kind in {"datetime", "text"}:
            try:
                return date_value(value)
            except InvalidQuery:
                pass
        raise UnavailableValue("A referenced value is not an ISO date or timestamp.")
    if kind == "number":
        return Decimal(value)
    return value


def predicate(spec, allow_cache):
    object_fields(spec, {"column", "operator", "value", "as"}, {"column", "operator"})
    key = column(spec["column"])
    op = choices(spec["operator"], {*OPERATORS, "contains", "blank", "not_blank"})
    mode = choices(spec.get("as", "auto"), {"auto", "decimal", "date"})
    value = spec.get("value")
    if op in {"blank", "not_blank"}:
        if "value" in spec:
            raise InvalidQuery("A blank check takes no comparison value.")
        return lambda cells: (read_cell(cells.get(key), allow_cache)[1] is None) == (op == "blank")
    if op == "contains":
        if mode != "auto" or not isinstance(value, str) or not 1 <= len(value) <= 256:
            raise InvalidQuery("Contains requires a nonempty search string.")
        needle = value.casefold()
        return lambda cells: needle in str(read_cell(cells.get(key), allow_cache)[1] or "").casefold()
    if mode == "decimal" or type(value) in {int, Decimal}:
        value = decimal(value)
    elif mode == "date":
        value = date_value(value)
    elif type(value) not in {str, bool} or isinstance(value, str) and len(value) > 512:
        raise InvalidQuery("A filter requires a supported scalar comparison value.")
    compare = OPERATORS[op]

    def matches(cells):
        left = typed(cells.get(key), mode, allow_cache)
        if left is None:
            return False
        if type(left) is not type(value):
            return op == "ne"
        return compare(left, value)

    return matches


class Scope:
    def __init__(self, dataset, query, check):
        self.sheet = sheet_for(dataset, query.get("sheet"))
        self.start = integer(query.get("start_row", 1), 1, MAX_ROWS)
        self.end = integer(query.get("end_row", MAX_ROWS), self.start, MAX_ROWS)
        self.header = integer(query["header_row"], 1, MAX_ROWS) if "header_row" in query else None
        self.cache = choices(query.get("formula_cache", "reject"), {"reject", "accept_unverified"}) == "accept_unverified"
        self.filters = [predicate(spec, self.cache) for spec in limited_list(query.get("filters", []), 8)]
        self.scanned = self.matched = 0
        self.check = check

    def scan(self, include_empty=False):
        for row, cells, hidden, style in self.sheet.rows(self.start, self.end):
            if not self.scanned % 256:
                self.check()
            if row == self.header or not include_empty and not any(
                item["type"] != "blank" or "formula_status" in item for item in cells.values()
            ):
                continue
            self.scanned += 1
            if all(test(cells) for test in self.filters):
                self.matched += 1
                yield row, cells, hidden, style

    def coverage(self):
        return {"sheet": self.sheet.name, "start_row": self.start, "end_row": self.end,
                "scan_status": "complete",
                "excluded_header_row": self.header, "rows_scanned": self.scanned, "rows_matched": self.matched,
                "scope": "worksheet" if self.start == 1 and self.end == MAX_ROWS else "range",
                "filters_applied": bool(self.filters), "formula_cache": "accepted_unverified" if self.cache else "reject"}


def window(query):
    return integer(query.get("offset", 0), 0, MAX_ROWS), integer(query.get("limit", 25), 1, ROW_LIMIT)


def selection(query):
    return [column(value) for value in limited_list(query.get("columns", []), MAX_COLUMNS)] or None


def order_key(value):
    if value is None:
        return 0, ""
    if isinstance(value, bool):
        return 1, value
    if isinstance(value, Decimal):
        return 2, value
    if isinstance(value, datetime):
        return 3, value
    return 4, str(value)


def rows_query(dataset, query, check):
    object_fields(query, COMMON | {"columns", "offset", "limit", "sort", "text", "max_bytes"})
    scope = Scope(dataset, query, check)
    columns = selection(query)
    offset, limit = window(query)
    max_bytes = integer(query.get("max_bytes", RESPONSE_BYTES), 256, RESPONSE_BYTES)
    sort = query.get("sort")
    # Sorting uses a bounded heap, but visits every matching row in the scope.
    def result_rows():
        if query["op"] != "search":
            yield from scope.scan(include_empty=query["op"] == "rows")
            return
        text = query.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= 256:
            raise InvalidQuery("Search requires nonempty text of at most 256 characters.")
        for row, cells, hidden, style in scope.scan():
            matches = [column_name(col) for col, value in cells.items() if (not columns or col in columns) and (
                text.casefold() in str(value.get("value") if value.get("value") is not None else "").casefold()
                or text.casefold() in (value.get("formula") or "").casefold()
            )]
            if matches:
                yield row, cells, hidden, style, matches

    records = result_rows()
    matches = 0

    def counted():
        nonlocal matches
        for record in records:
            matches += 1
            yield record

    if sort is not None:
        object_fields(sort, {"column", "direction", "as"}, {"column"})
        direction = choices(sort.get("direction", "asc"), {"asc", "desc"})
        mode = choices(sort.get("as", "auto"), {"auto", "decimal", "date"})
        key = column(sort["column"])
        if offset + limit > 2_000:
            raise InvalidQuery("Sorted results support up to a 2,000-row window. Narrow the filter.")
        nearest = heapq.nsmallest if direction == "asc" else heapq.nlargest
        selected = islice(nearest(offset + limit, counted(),
                                  key=lambda item: order_key(typed(item[1].get(key), mode, scope.cache))), offset, None)
    else:
        selected = counted()
    views, size = [], 2
    for index, (row, cells, hidden, style, *extra) in enumerate(selected):
        if sort is None and index < offset or len(views) >= limit:
            continue
        view = scope.sheet.row_view(row, cells, hidden, style, columns)
        if extra:
            view["match_columns"] = extra[0]
        size += len(encode(view)) + 1
        if size > max_bytes:
            raise SpreadsheetLimit("Requested rows exceed the result byte budget. Request fewer rows or columns.")
        views.append(view)
    return {"rows": views, "matching_rows": matches, "offset": offset, "coverage": scope.coverage(),
            "more_rows": matches > offset + len(views)}


class Metric:
    def __init__(self, op):
        self.op = op
        self.count = self.blanks = 0
        self.total = self.squares = Decimal(0)
        self.minimum = self.maximum = None
        self.values = [] if op == "median" else set() if op == "distinct_count" else None
        self.currency = None
        self.unmarked = False
        self.reference = None

    def add(self, value, currency, reference=None, strict_currency=False):
        if value is None:
            self.blanks += 1
            return
        self.count += 1
        if self.op in NUMERIC:
            if currency:
                if self.currency and self.currency != currency:
                    raise UnavailableValue("The requested calculation combines different currencies.")
                self.currency = currency
            else:
                self.unmarked = True
            if strict_currency and self.currency and self.unmarked:
                raise UnavailableValue("Some of the amounts have no currency while others specify one.")
        if self.op in {"sum", "avg", "stddev_pop", "percent_of_total"}:
            self.total += value
        if self.op == "median":
            self.values.append(value)
        elif self.op == "distinct_count":
            self.values.add((type(value).__name__, value))
        elif self.op == "min" and (self.minimum is None or value < self.minimum):
            self.minimum, self.reference = value, reference
        elif self.op == "max" and (self.maximum is None or value > self.maximum):
            self.maximum, self.reference = value, reference
        elif self.op == "stddev_pop":
            self.squares += value * value

    def result(self, overall):
        if self.op == "count":
            return self.count
        if self.op == "count_blank":
            return self.blanks
        if self.op == "distinct_count":
            return len(self.values)
        if self.op == "sum":
            return self.total
        if not self.count:
            return None
        if self.op == "min":
            return self.minimum
        if self.op == "max":
            return self.maximum
        with localcontext() as precision:
            precision.prec = 34
            if self.op == "avg":
                return self.total / self.count
            if self.op == "median":
                self.values.sort()
                middle = self.count // 2
                return self.values[middle] if self.count % 2 else (self.values[middle - 1] + self.values[middle]) / 2
            if self.op == "percent_of_total":
                return self.total * 100 / overall.total if overall.total else None
        # Subtract exact sums before rounding the variance.
        numerator = self.squares * self.count - self.total * self.total
        with localcontext() as precision:
            precision.prec = 34
            return (numerator / (self.count * self.count)).sqrt()


def metrics_for(specs):
    definitions = []
    for spec in limited_list(specs, 8, 1):
        object_fields(spec, {"function", "column", "as", "expression"}, {"function"})
        op = choices(spec["function"], METRICS)
        key = column(spec["column"]) if "column" in spec else None
        mode = choices(spec.get("as", "auto"), {"auto", "decimal"})
        if op not in NUMERIC and mode != "auto":
            raise InvalidQuery("Decimal coercion is available for numeric calculations.")
        expression = None
        if "expression" in spec:
            if key is not None or op not in NUMERIC:
                raise InvalidQuery("An expression replaces the column of a numeric calculation.")
            expression = numeric_expression(spec["expression"], mode)
        if key is None and expression is None and op != "count":
            raise InvalidQuery("This calculation requires a column or a numeric expression.")
        definitions.append((op, key, mode, expression))
    return definitions


ARITHMETIC = {"add": operator.add, "subtract": operator.sub, "multiply": operator.mul, "divide": operator.truediv}


def numeric_expression(spec, mode, depth=0):
    if isinstance(spec, str):
        key = column(spec)

        def leaf(cells, cache):
            value = typed(cells.get(key), mode, cache)
            if value is not None and not isinstance(value, Decimal):
                raise UnavailableValue("A numeric expression references a nonnumeric column.")
            return value

        return leaf
    if depth >= 3:
        raise InvalidQuery("A numeric expression can nest at most three operations.")
    object_fields(spec, {"operator", "left", "right"}, {"operator", "left", "right"})
    op = choices(spec["operator"], ARITHMETIC)
    left = numeric_expression(spec["left"], mode, depth + 1)
    right = numeric_expression(spec["right"], mode, depth + 1)

    def calculate(cells, cache):
        a, b = left(cells, cache), right(cells, cache)
        if a is None or b is None:
            raise UnavailableValue("A numeric expression references a blank cell. Filter out missing inputs explicitly.")
        if op == "divide":
            if not b:
                raise UnavailableValue("A numeric expression divides by zero.")
            with localcontext() as precision:
                precision.prec = 34
                result = a / b
        else:
            result = ARITHMETIC[op](a, b)
        if result and not -324 <= result.adjusted() <= 308:
            raise UnavailableValue("A numeric expression produced a value outside the supported numeric range.")
        return result

    return calculate


def key_fields(specs):
    fields = []
    for spec in limited_list(specs, 4):
        if isinstance(spec, str):
            fields.append((column(spec), None))
        else:
            object_fields(spec, {"column", "bucket"}, {"column", "bucket"})
            fields.append((column(spec["column"]), choices(spec["bucket"], {"month", "year"})))
    return fields


def group_key(cells, keys, cache):
    result = []
    for key, bucket in keys:
        item = cells.get(key)
        if bucket:
            date = typed(item, "date", cache)
            value = (f"{date.year:04d}-{date.month:02d}" if bucket == "month" else f"{date.year:04d}") if date else None
            result.append(("date_bucket", value))
        else:
            kind, value = read_cell(item, cache)
            result.append((kind, Decimal(value) if kind == "number" else value))
    return tuple(result)


def key_view(key):
    return [{"type": kind, "value": str(value) if isinstance(value, Decimal) else value} for kind, value in key]


def metric_value(cells, definition, cache):
    op, col, mode, expression = definition
    if expression is not None:
        return expression(cells, cache), None
    if col is None:
        return True, None
    item = cells.get(col)
    raw = typed(item, mode, cache)
    if op in NUMERIC and raw is not None and not isinstance(raw, Decimal):
        raise UnavailableValue("A calculation column contains nonnumeric data. Select the data rows or opt into decimal text coercion.")
    return raw, item.get("currency") if item else None


def cell_currency(item):
    if not item:
        return None
    if item.get("currency"):
        return item["currency"]
    fmt = item.get("number_format", "")
    if not isinstance(fmt, str):
        return None
    explicit = CURRENCY.search(fmt)
    if explicit:
        return explicit[0].upper()
    if "€" in fmt:
        return "EUR"
    if "£" in fmt:
        return "GBP"
    # A bare dollar or yen symbol cannot establish a currency code.
    for symbol in ("$", "¥"):
        if symbol in re.sub(r"\[\$-[^\]]+\]", "", fmt):
            return symbol
    return None


def aggregation_sources(dataset, query, check):
    if "sources" not in query:
        yield Scope(dataset, query, check), {}, None, None, None
        return
    if query.keys() & (COMMON - {"op", "formula_cache"}):
        raise InvalidQuery("An aggregate uses a sheet scope or a list of sources.")
    for spec in limited_list(query["sources"], 32, 1):
        object_fields(spec, COMMON - {"op", "formula_cache"} | {"column_map", "detail_column", "currency_column", "currency"},
                      {"sheet", "column_map"})
        mapping = spec["column_map"]
        if not isinstance(mapping, dict) or not 1 <= len(mapping) <= 16:
            raise InvalidQuery("Each analytical source requires a bounded column map.")
        mapping = {column(key): column(value) for key, value in mapping.items()}
        detail = column(spec["detail_column"]) if "detail_column" in spec else None
        currency_key = column(spec["currency_column"]) if "currency_column" in spec else None
        currency = spec.get("currency")
        if currency is not None and (not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency)):
            raise InvalidQuery("Use an uppercase currency code.")
        yield Scope(dataset, {**spec, "formula_cache": query.get("formula_cache", "reject")}, check), mapping, detail, currency_key, currency


def aggregate_rows(sources, combine):
    for scope, mapping, detail, currency_key, currency in sources:
        for row, original, _, _ in scope.scan():
            if detail:
                _, label = read_cell(original.get(detail), scope.cache)
                if isinstance(label, str) and DETAIL_LABEL.fullmatch(label.strip()):
                    scope.matched -= 1
                    continue
            row_currency = currency
            if currency_key:
                _, marked = read_cell(original.get(currency_key), scope.cache)
                if marked is not None:
                    if not isinstance(marked, str) or not re.fullmatch(r"[A-Za-z]{3}", marked.strip()):
                        raise UnavailableValue("A currency column contains an invalid code.")
                    marked = marked.strip().upper()
                    if currency and marked != currency:
                        raise UnavailableValue("The row currency conflicts with the column currency.")
                    row_currency = marked
            cells = ({alias: original.get(source) for alias, source in mapping.items()} if combine else original)
            yield scope, row, cells, mapping, row_currency


def aggregate(dataset, query, check):
    object_fields(query, COMMON | {"sources", "group_by", "metrics", "offset", "limit", "sort_metric", "direction", "having_count_min"},
                  {"metrics"})
    combine = "sources" in query
    sources = list(aggregation_sources(dataset, query, check))
    for index, (scope, *_) in enumerate(sources):
        for previous, *_ in sources[:index]:
            if scope.sheet is previous.sheet and max(scope.start, previous.start) <= min(scope.end, previous.end):
                raise InvalidQuery("Aggregate source ranges must not overlap.")
    definitions = metrics_for(query["metrics"])
    keys = key_fields(query.get("group_by", []))
    if combine:
        if any(expression for _, _, _, expression in definitions):
            raise InvalidQuery("An aggregate with multiple sources requires measured columns.")
        expected = {col for col, _ in keys} | {col for _, col, _, _ in definitions if col}
        if any(not expected <= mapping.keys() for _, mapping, *_ in sources):
            raise InvalidQuery("Each source must map every measured and grouped column.")
    offset, limit = window(query)
    having = integer(query.get("having_count_min", 1), 1, MAX_ROWS)
    sort_metric = integer(query.get("sort_metric", 0), 0, len(definitions) - 1)
    direction = choices(query.get("direction", "desc"), {"asc", "desc"})
    overall = [Metric(op) if keys and op == "percent_of_total" else None for op, *rest in definitions]
    units = [set() for _ in definitions]
    groups = {} if keys else {(): (0, [Metric(op) for op, *rest in definitions])}
    with localcontext() as precision:
        precision.prec = 1_400
        for scope, row, cells, mapping, row_currency in aggregate_rows(sources, combine):
            key = group_key(cells, keys, scope.cache)
            if combine and any(value is None for _, value in key):
                raise UnavailableValue("A matching record has no value for the requested grouping.")
            group = groups.get(key)
            if group is None:
                if len(groups) >= GROUP_LIMIT:
                    raise SpreadsheetLimit("Query exceeds 5,000 distinct groups. Narrow its range or filters.")
                group = (0, [Metric(op) for op, *rest in definitions])
            count, metrics = group
            for index, (metric, definition) in enumerate(zip(metrics, definitions)):
                value, currency = metric_value(cells, definition, scope.cache)
                op, col, _, _ = definition
                reference = None
                if col and op in NUMERIC and value is not None:
                    styled_currency = currency or (cell_currency(cells.get(col)) if combine else None)
                    if row_currency and styled_currency and styled_currency not in {row_currency, "$", "¥"}:
                        raise UnavailableValue("A cell currency conflicts with its specified currency.")
                    currency = row_currency or styled_currency
                    if combine:
                        units[index].add(currency)
                        if len(units[index]) > 1:
                            raise UnavailableValue("The calculation has different or unspecified currencies. Use one comparable currency at a time.")
                    if op in {"min", "max"}:
                        reference = {"sheet": scope.sheet.name, "cell": column_name(mapping.get(col, col)) + str(row)}
                metric.add(value, currency, reference, combine)
                if overall[index] is not None:
                    overall[index].add(value, currency, strict_currency=combine)
            groups[key] = (count + 1, metrics)
        output = []
        for index, (key, (count, metrics)) in enumerate(groups.items()):
            if not index % 256:
                check()
            if not keys or count >= having:
                values = [metric.result(overall[i] or metric) for i, metric in enumerate(metrics)]
                output.append((key, count, values, metrics))
    output.sort(key=lambda result: order_key(result[2][sort_metric]), reverse=direction == "desc")
    return {"groups": [{"key": key_view(key),
                        "row_count": count, "values": [str(value) if isinstance(value, Decimal) else value for value in values],
                        **({"references": [m.reference for m in metrics], "currencies": [m.currency for m in metrics],
                            "numeric_counts": [m.count for m in metrics]} if combine else {})}
                       for key, count, values, metrics in output[offset:offset + limit]],
            "metric_definitions": query["metrics"], "group_count": len(output), "offset": offset,
            "more_groups": len(output) > offset + limit,
            "coverage": [scope.coverage() for scope, *_ in sources] if combine else sources[0][0].coverage()}


def compare(dataset, query, check):
    object_fields(query, {"op", "left", "right", "limit"}, {"left", "right"})
    limit = integer(query.get("limit", 25), 1, ROW_LIMIT)
    outputs = []
    for side in (query["left"], query["right"]):
        object_fields(side, COMMON - {"op"} | {"columns"}, {"sheet", "columns"})
        scope = Scope(dataset, side, check)
        keys = key_fields(limited_list(side["columns"], 4, 1))
        counts = {}
        for _, cells, _, _ in scope.scan():
            key = group_key(cells, keys, scope.cache)
            counts[key] = counts.get(key, 0) + 1
        outputs.append((scope, counts, len(keys)))
    (left, first, left_width), (right, second, right_width) = outputs
    if left_width != right_width:
        raise InvalidQuery("Compare the same number of key columns on both worksheets.")
    totals = {"equal_keys": 0, "unequal_counts": 0, "left_only": 0, "right_only": 0}

    def differences():
        for index, key in enumerate(first.keys() | second.keys()):
            if not index % 256:
                check()
            a, b = first.get(key, 0), second.get(key, 0)
            bucket = "equal_keys" if a == b else "left_only" if not b else "right_only" if not a else "unequal_counts"
            totals[bucket] += 1
            if a != b:
                yield {"key": key_view(key), "left_count": a, "right_count": b}

    changed = heapq.nsmallest(limit, differences(), key=lambda entry: encode(entry["key"]))
    return {"counts": totals, "differences": changed,
            "more_differences": sum(totals.values()) - totals["equal_keys"] > limit,
            "coverage": [left.coverage(), right.coverage()]}


def context(dataset, query, check):
    object_fields(query, {"op", "max_bytes"}, {"max_bytes"})
    budget = integer(query["max_bytes"], 256, RESPONSE_BYTES)
    data = []
    size = 2
    for sheet in dataset.sheets.values():
        item = {"sheet": sheet.name, "visibility": sheet.metadata["visibility"], "rows": []}
        size += len(encode(item)) + 1
        for row, cells, hidden, style in sheet.rows():
            check()
            value = sheet.row_view(row, cells, hidden, style)
            size += len(encode(value)) + 1
            if size > budget:
                return {"mode": "structured_queries_required", "analysis_coverage": "none", "workbook": None}
            item["rows"].append(value)
        data.append(item)
    return {"mode": "full_rows", "analysis_coverage": "all_stored_rows_provided", "workbook": data}


def schema(dataset, query):
    object_fields(query, {"op", "sheet", "header_row"})
    sheet = sheet_for(dataset, query.get("sheet"))
    row = integer(query.get("header_row", sheet.first or 1), 1, MAX_ROWS)
    _, cells, _, _ = next(sheet.rows(row, row), (None, {}, False, None))
    return {"metadata": sheet.describe(), "header_row": row,
            "headers": [{"column": column_name(col), "cell": cells.get(str(col))} for col in sorted(sheet.columns)],
            "structure": {name: sheet.metadata.get(name, []) for name in ("columns", "merges", "tables")},
            "analysis_coverage": "schema_only"}


def export_rows(dataset, query, check):
    object_fields(query, COMMON | {"columns"})
    scope = Scope(dataset, query, check)
    cols = selection(query) or [str(col) for col in sorted(scope.sheet.columns)]
    if not cols:
        raise InvalidQuery("Select at least one populated column to export.")
    records = []
    count = size = 0
    if scope.header:
        records.extend(scope.sheet.rows(scope.header, scope.header))
    for record in scope.scan():
        count += 1
        if count > EXPORT_ROWS or (count + 1) * len(cols) > EXPORT_CELLS:
            raise SpreadsheetLimit("Export exceeds 5,000 rows or 25,000 cells. Narrow the filters or columns.")
        size += sum(len(encode(record[1].get(col))) for col in cols)
        if size > 1_000_000:
            raise SpreadsheetLimit("Export source exceeds the size limit. Narrow the filters or columns.")
        records.append(record)
    book = Workbook()
    sheet = book.active
    sheet.title = "Results"
    with BytesIO() as output:
        try:
            for dest_row, (_, values, _, _) in enumerate(records, 1):
                check()
                for dest_col, source_col in enumerate(cols, 1):
                    kind, value = read_cell(values.get(source_col), scope.cache)
                    if kind == "number" and value is not None and len(Decimal(value).as_tuple().digits) <= 15:
                        value = Decimal(value)
                    if isinstance(value, str) and ILLEGAL_CHARACTERS_RE.search(value):
                        raise UnavailableValue("A filtered export cell contains characters Excel cannot store.")
                    entry = sheet.cell(row=dest_row, column=dest_col, value=value)
                    if isinstance(value, str):
                        entry.data_type = "s"
            book.save(output)
            raw = output.getvalue()
        finally:
            book.close()
    if len(raw) > EXPORT_BYTES:
        raise SpreadsheetLimit("The generated file exceeds 512 KiB. Narrow the filters or columns.")
    return {"artifact": {"filename": "spreadsheet-results.xlsx",
                         "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         "base64": base64.b64encode(raw).decode()}, "coverage": scope.coverage()}


def execute(dataset, query, check):
    if not isinstance(query, dict) or "op" not in query:
        raise InvalidQuery("Each tool query requires an operation.")
    op = choices(query["op"], {"rows", "search", "aggregate", "compare", "context", "schema", "export"})
    if op == "schema":
        return schema(dataset, query)
    if op in {"rows", "search"}:
        return rows_query(dataset, query, check)
    return {"aggregate": aggregate, "compare": compare, "context": context, "export": export_rows}[op](dataset, query, check)
