"""Bulk input for the Claude assistant: pasted `KPI, Source` lines or an .xlsx/.csv sheet.

Pasted lines split on a tab when there is one, else on the LAST comma, so
"GDP, current prices, IMF" is KPI "GDP, current prices" and source "IMF". A line that starts
with a double quote is read as CSV ("GDP, current prices",IMF). Tab and CSV lines may carry a
third field, notes. Blank lines are ignored; a line without a KPI or a source is reported as
invalid, never dropped silently. Duplicates (ignoring case and repeated spaces, notes
included) are merged and counted. More than MAX_ROWS rows after merging is refused, never
truncated (spec settled point 9).
"""

from __future__ import annotations

import csv
import re

from app import watch_import

MAX_ROWS = 200
TOO_MANY = f"split into batches of {MAX_ROWS}"
NAME_MAX = 200  # as for custom KPI and source names
NOTES_MAX = 500
MAX_TEXT = 1_000_000  # characters of pasted text
MAX_LINES = 5000

COLUMNS = (("kpi_name", "KPI name"), ("source_name", "Source name"))
OPTIONAL_COLUMNS = (("notes", "Notes"),)
_HEADER = (watch_import._norm("KPI name"), watch_import._norm("Source name"))


def _clean(v) -> str:
    return re.sub(r"\s+", " ", "" if v is None else str(v)).strip()


def _row(kpi, source, notes) -> tuple[dict | None, str | None]:
    """(row, None) or (None, the reason the line is invalid)."""
    kpi, source, notes = _clean(kpi), _clean(source), _clean(notes)
    if not kpi:
        return None, "missing KPI name"
    if not source:
        return None, "missing source name"
    if len(kpi) > NAME_MAX:
        return None, f"KPI name too long (max {NAME_MAX} characters)"
    if len(source) > NAME_MAX:
        return None, f"source name too long (max {NAME_MAX} characters)"
    if len(notes) > NOTES_MAX:
        return None, f"notes too long (max {NOTES_MAX} characters)"
    return {"kpi_name": kpi, "source_name": source, "notes": notes or None}, None


def _fields(line: str) -> list[str] | str:
    """The fields of one pasted line, or the reason it cannot be split."""
    if "\t" in line:
        try:  # tab-separated, with quotes handled as a spreadsheet copy writes them
            fields = next(csv.reader([line], delimiter="\t"))
        except (csv.Error, StopIteration):
            return "unreadable tab-separated line"
    elif line.lstrip().startswith('"'):
        try:
            fields = next(csv.reader([line.strip()]))
        except (csv.Error, StopIteration):
            return "unreadable quoted line"
    else:
        kpi, comma, source = line.rpartition(",")
        if not comma:
            return "no source: write 'KPI, Source'"
        fields = [kpi, source]
    while len(fields) > 2 and not fields[-1].strip():
        fields.pop()  # trailing empty cells
    if len(fields) < 2:
        return "no source: write 'KPI, Source'"
    if len(fields) > 3:
        return "too many fields (KPI, source and notes at most)"
    return fields


def _finish(items: list[tuple[int, list | str]]) -> dict:
    rows: list[dict] = []
    invalid: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    merged = 0
    for line, fields in items:
        if isinstance(fields, str):
            invalid.append({"line": line, "reason": fields})
            continue
        row, reason = _row(*fields, *([None] * (3 - len(fields))))
        if row is None:
            invalid.append({"line": line, "reason": reason})
            continue
        key = (row["kpi_name"].casefold(), row["source_name"].casefold(),
               (row["notes"] or "").casefold())
        if key in seen:
            merged += 1
            continue
        seen.add(key)
        rows.append(row)
    if len(rows) > MAX_ROWS:
        raise ValueError(TOO_MANY)
    return {"rows": rows, "invalid": invalid, "merged_duplicates": merged}


def _is_header(fields) -> bool:
    return (not isinstance(fields, str)
            and tuple(watch_import._norm(f) for f in fields[:2]) == _HEADER)


def parse_paste(text: str) -> dict:
    """{"rows": [{kpi_name, source_name, notes}], "invalid": [{line, reason}],
    "merged_duplicates": n}. Raises ValueError over MAX_ROWS rows or for oversized text."""
    text = text or ""
    if len(text) > MAX_TEXT:
        raise ValueError("text too long (max 1,000,000 characters)")
    # split on "\n" only, so line numbers match what the owner sees (splitlines also breaks
    # on form feeds, vertical tabs and Unicode separators)
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    if len(lines) > MAX_LINES:
        raise ValueError(f"too many lines (max {MAX_LINES}); {TOO_MANY}")
    items: list[tuple[int, list | str]] = []
    for n, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        fields = _fields(line)
        if not items and _is_header(fields):
            continue
        items.append((n, fields))
    return _finish(items)


def parse_file(filename: str, data: bytes) -> dict:
    """The same dict for an .xlsx or .csv sheet with the columns `KPI name`, `Source name`
    and optional `Notes` (case and spaces ignored). `line` is the sheet row (header = 1).
    Raises ValueError (watch_import.SheetError) for an unreadable sheet or a missing column."""
    name = (filename or "").lower()
    if name.endswith(".xlsx"):
        grid = watch_import._xlsx_rows(data)
    elif name.endswith(".csv"):
        grid = watch_import._csv_rows(data)
    else:
        raise watch_import.SheetError("unsupported file type (use .xlsx or .csv)")
    if not grid:
        raise watch_import.SheetError("empty file")
    header = [watch_import._norm(h) for h in grid[0]]
    index: dict[str, int] = {}
    for key, label in COLUMNS:
        if watch_import._norm(label) not in header:
            raise watch_import.SheetError(f"missing column: {label}")
        index[key] = header.index(watch_import._norm(label))
    for key, label in OPTIONAL_COLUMNS:
        if watch_import._norm(label) in header:
            index[key] = header.index(watch_import._norm(label))
    if len(grid) - 1 > watch_import.MAX_ROWS:
        raise watch_import.SheetError(f"too many rows (max {watch_import.MAX_ROWS}); {TOO_MANY}")
    items: list[tuple[int, list | str]] = []
    for n, raw in enumerate(grid[1:], start=2):
        vals = [watch_import._cell(raw[index[k]]) if k in index and index[k] < len(raw) else ""
                for k in ("kpi_name", "source_name", "notes")]
        if not any(vals):
            continue
        items.append((n, vals))
    return _finish(items)


def check_rows(rows: list[dict]) -> list[dict]:
    """Rows sent to POST /batches, cleaned and de-duplicated as for parsing. ValueError for
    the first invalid row ("row n: reason") or over MAX_ROWS rows."""
    items = [(n, [r.get("kpi_name"), r.get("source_name"), r.get("notes")])
             for n, r in enumerate(rows, start=1)]
    res = _finish(items)
    if res["invalid"]:
        first = res["invalid"][0]
        raise ValueError(f"row {first['line']}: {first['reason']}")
    return res["rows"]
