"""Shared SDMX-CSV reader for the SDMX portals (OECD; Plan 3b Task 5).

SDMX-CSV (1.0, and 2.0 without label columns) is one observation per line:

- 1.0: ``DATAFLOW``, then the dimensions, ``OBS_VALUE``, then the attributes.
- 2.0: ``STRUCTURE``, ``STRUCTURE_ID``, optional ``STRUCTURE_NAME``, ``ACTION``, then the same.

Dimensions come before ``OBS_VALUE`` and attributes after it (the SDMX-CSV spec), which is how
dimensions are told apart without fetching the data structure. ``TIME_PERIOD`` is the time
dimension wherever it sits (OECD puts it last among the dimensions).

Canonical rows:
- ``country`` is ``REF_AREA`` as given: ISO3 for countries, the portal's own code for
  aggregates (OECD, EA20, G20, ...). A flow without ``REF_AREA`` is rejected.
- ``indicator`` is ``<series id>|<code>`` where the code is the first of MEASURE, INDICATOR,
  TRANSACTION, SUBJECT that is a dimension (the series id alone when none is). The series id
  prefix keeps indicator codes unique to one series, as the curated contract requires.
- ``dims``: every other dimension except REF_AREA and TIME_PERIOD, plus the ``UNIT_MULT``
  attribute when present (10^n multiplier: a value is only comparable with its multiplier).
  Because UNIT_MULT is part of the key, a change of multiplier alone (e.g. units to millions)
  shows up as the old key removed and a new key added, not as an altered value; the other
  attributes (OBS_STATUS, DECIMALS, BASE_PER, ...) are not stored.
- Every malformed input (bad header, wrong field count, csv.Error) raises ValueError, which
  the connector turns into a per-series failure.
- Observations with an empty ``OBS_VALUE`` give no row.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TextIO

from app.core.canonical import RawRow

INDICATOR_DIMS = ("MEASURE", "INDICATOR", "TRANSACTION", "SUBJECT")
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_V1 = ("DATAFLOW",)
_V2 = ("STRUCTURE", "STRUCTURE_ID")


@dataclass(frozen=True)
class Layout:
    width: int
    ref_area: int
    time: int
    value: int
    dims: list[str]           # dimension ids kept in RawRow.dims, in file order
    dim_idx: list[int]
    indicator_dim: str | None
    indicator_idx: int | None
    unit_mult: int | None


def layout(header: Sequence[str]) -> Layout:
    """Column layout of an SDMX-CSV header; ValueError when it is not SDMX-CSV we can read."""
    h = [c.strip().lstrip("﻿") for c in header]
    if tuple(h[:1]) == _V1:
        start = 1
    elif tuple(h[:2]) == _V2:
        if "ACTION" not in h[2:4]:
            raise ValueError("not SDMX-CSV: no ACTION column")
        start = h.index("ACTION") + 1
    else:
        raise ValueError("not SDMX-CSV: first column is not DATAFLOW or STRUCTURE")
    bad = [c for c in h[start:] if not _ID.fullmatch(c)]
    if bad:
        raise ValueError(f"not plain SDMX-CSV: unexpected column {bad[0][:40]!r}")
    for need in ("REF_AREA", "TIME_PERIOD", "OBS_VALUE"):
        if need not in h:
            raise ValueError(f"SDMX-CSV has no {need} column")
    value = h.index("OBS_VALUE")
    ref_area, time = h.index("REF_AREA"), h.index("TIME_PERIOD")
    if not (start <= ref_area < value and start <= time < value):
        raise ValueError("SDMX-CSV: REF_AREA and TIME_PERIOD must come before OBS_VALUE")
    dims = [(c, i) for i, c in enumerate(h[start:value], start) if i not in (ref_area, time)]
    ind = next((c for c in INDICATOR_DIMS if c in dict(dims)), None)
    ind_idx = h.index(ind) if ind else None
    kept = [(c, i) for c, i in dims if c != ind]
    unit_mult = h.index("UNIT_MULT") if "UNIT_MULT" in h[value + 1:] else None
    return Layout(width=len(h), ref_area=ref_area, time=time, value=value,
                  dims=[c for c, _ in kept], dim_idx=[i for _, i in kept],
                  indicator_dim=ind, indicator_idx=ind_idx, unit_mult=unit_mult)


def _records(f: TextIO) -> tuple[Layout, Iterator[tuple[int, list[str]]]]:
    reader = csv.reader(f)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("SDMX-CSV is empty") from None
    except csv.Error as e:
        raise ValueError(f"SDMX-CSV header: {e}") from None
    lay = layout(header)

    def gen() -> Iterator[tuple[int, list[str]]]:
        line = 1
        try:
            for line, rec in enumerate(reader, 2):
                if not rec:
                    continue
                if len(rec) != lay.width:
                    raise ValueError(f"SDMX-CSV line {line} has {len(rec)} fields, "
                                     f"expected {lay.width}")
                yield line, rec
        except csv.Error as e:  # e.g. a field over the csv module's size limit
            raise ValueError(f"SDMX-CSV after line {line}: {e}") from None

    return lay, gen()


def _indicator(series: str, lay: Layout, rec: list[str]) -> str:
    return f"{series}|{rec[lay.indicator_idx]}" if lay.indicator_idx is not None else series


def rows(f: TextIO, series: str) -> Iterator[RawRow]:
    """Canonical raw rows of one SDMX-CSV file fetched for ``series``."""
    lay, recs = _records(f)
    for _line, rec in recs:
        value = rec[lay.value].strip()
        if not value:
            continue
        dims = {c: rec[i] for c, i in zip(lay.dims, lay.dim_idx)}
        if lay.unit_mult is not None and rec[lay.unit_mult]:
            dims["UNIT_MULT"] = rec[lay.unit_mult]
        yield RawRow(dataset=series, indicator=_indicator(series, lay, rec),
                     country=rec[lay.ref_area], period=rec[lay.time], value=value, dims=dims)


def indicator_codes(f: TextIO, series: str) -> dict[str, int]:
    """Indicator code -> number of observations with a value, in first-seen order (a full
    pass that also checks every line, so a malformed file fails before any row is used)."""
    lay, recs = _records(f)
    out: dict[str, int] = {}
    for _line, rec in recs:
        if rec[lay.value].strip():
            code = _indicator(series, lay, rec)
            out[code] = out.get(code, 0) + 1
    return out
