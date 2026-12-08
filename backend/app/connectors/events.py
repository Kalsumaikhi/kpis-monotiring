"""Shared helpers for event-level sources (UCDP GED, ACLED), aggregated per spec §5.2.

Both connectors page through a JSON API, stream each page to a temporary file, check it, and
append the few fields they need to one gzip JSON-lines raw file:

    {"format": "kpi-events/2", "source": <slug>, ...header...}
    [event id, country, "YYYY-MM-DD", type, fatalities]      one line per event
    {"end": true, "events": N}

The end line guards against a truncated file, and parse fails when the event ids are not all
distinct (a page served twice, or pages that overlap). Parse depends only on this file and turns it into
country x month rows: `events` and `fatalities` per country and month, plus
`events_<type>` / `fatalities_<type>` for each event type that occurred in that month (a type
with no events gives no row). Rows are sorted, so parsing is deterministic.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from array import array
from collections import defaultdict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from app.core.canonical import RawRow

FORMAT = "kpi-events/2"
USER_AGENT = "KPI-Monitor/1.0"
_DATE = re.compile(r"(\d{4})-(\d{2})-\d{2}")


def fetch_json(client: httpx.Client, url: str, params: Mapping[str, Any], part: Path,
               label: str, timeout: float = 180.0) -> Any:
    """GET one page, streamed to `part`, then parsed. Errors carry the status code only (never
    the URL or httpx text, which may carry a key: see base.py)."""
    try:
        with client.stream("GET", url, params=params, timeout=timeout,
                           headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"{label} returned HTTP {resp.status_code}")
            with part.open("wb") as f:
                for chunk in resp.iter_bytes(1 << 20):
                    f.write(chunk)
    except httpx.HTTPError as e:
        raise RuntimeError(f"{label} failed ({type(e).__name__})") from None
    try:
        with part.open("rb") as f:
            return json.load(f)
    except (ValueError, UnicodeDecodeError):
        raise ValueError(f"{label} is not JSON (format change or error page)") from None


class RawWriter:
    """Writes the raw file to `<dest>.part` and moves it into place on close(ok=True)."""

    def __init__(self, dest: Path, header: dict):
        self.dest = dest
        self.tmp = dest.with_name(dest.name + ".part")
        self.f = gzip.open(self.tmp, "wt", encoding="utf-8", newline="\n")
        self.f.write(json.dumps({"format": FORMAT, **header}, ensure_ascii=False) + "\n")
        self.count = 0
        self.extra: dict = {}  # written on the end line; parse returns it as header["extra"]

    def event(self, eid: str | int, country: str, date: str, etype: str | int,
              fatalities: int) -> None:
        self.f.write(json.dumps([eid, country, date, etype, fatalities], ensure_ascii=False)
                     + "\n")
        self.count += 1

    def close(self, ok: bool) -> None:
        try:
            if ok:
                self.f.write(json.dumps({"end": True, "events": self.count, **self.extra},
                                        ensure_ascii=False) + "\n")
            self.f.close()
            if ok:
                self.tmp.replace(self.dest)
        finally:
            self.tmp.unlink(missing_ok=True)


def as_count(v: Any, what: str) -> int:
    """A non-negative integer from an int or a digit string, else ValueError."""
    if isinstance(v, bool):
        raise ValueError(f"unexpected {what}")
    if isinstance(v, int):
        n = v
    elif isinstance(v, str) and v.strip().isdigit():
        n = int(v.strip())
    else:
        raise ValueError(f"unexpected {what}")
    if n < 0:
        raise ValueError(f"unexpected {what}")
    return n


def _id_hash(eid: str | int) -> int:
    digest = hashlib.blake2b(f"{type(eid).__name__}:{eid}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "little", signed=True)


def check_event(country: Any, date: Any, what: str) -> tuple[str, str]:
    if not isinstance(country, str) or not country.strip():
        raise ValueError(f"{what}: event without a country")
    if not isinstance(date, str) or not _DATE.fullmatch(date):
        raise ValueError(f"{what}: unexpected event date")
    return country.strip(), date


def aggregate_raw(raw: Path, source: str, dataset: str,
                  type_code: Callable[[Any], str]) -> tuple[dict, list[RawRow]]:
    """Read a raw file (streamed: only the totals are kept in memory) and return its header and
    the country x month rows (see the module docstring), sorted by country, period, indicator.
    ValueError when the file is not complete or not in the expected format."""
    acc: dict[tuple[str, str, str], int] = defaultdict(int)
    ids = array("q")  # 8-byte hashes of the event ids: millions of events fit in a few MB
    n = 0
    end = None
    with gzip.open(raw, "rt", encoding="utf-8") as f:
        try:
            header = json.loads(f.readline() or "null")
        except ValueError:
            header = None
        if not isinstance(header, dict) or header.get("format") != FORMAT \
                or header.get("source") != source:
            raise ValueError(f"{source} raw file: unknown format")
        for line in f:
            item = json.loads(line)
            if isinstance(item, dict) and item.get("end") is True:
                end = item
                break
            if not isinstance(item, list) or len(item) != 5:
                raise ValueError(f"{source} raw file: unexpected event line")
            eid, country, date, etype, fatalities = item
            if isinstance(eid, bool) or not isinstance(eid, (str, int)) or str(eid) == "":
                raise ValueError(f"{source} raw file: event without an id")
            ids.append(_id_hash(eid))
            country, date = check_event(country, date, f"{source} raw file")
            fatalities = as_count(fatalities, f"{source} raw file: fatalities")
            period, t = date[:7], type_code(etype)
            for suffix in ("", f"_{t}"):
                acc[(country, period, f"events{suffix}")] += 1
                acc[(country, period, f"fatalities{suffix}")] += fatalities
            n += 1
        if end is None or end.get("events") != n or f.readline():
            raise ValueError(f"{source} raw file is truncated")
    header["extra"] = {k: v for k, v in end.items() if k not in ("end", "events")}
    unique = int(np.unique(np.frombuffer(ids, dtype=np.int64)).size) if n else 0
    if unique != n:
        raise ValueError(f"{source}: {n - unique} duplicate event ids across pages "
                         f"({unique} unique of {n})")
    rows = [RawRow(dataset=dataset, indicator=ind, country=c, period=p, value=v)
            for (c, p, ind), v in sorted(acc.items())]
    return header, rows
