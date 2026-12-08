"""SIPRI Arms Transfers Database connector (TIV import and export values).

Verified 2026-11-26/28 against the live site:
- armstrade.sipri.org (the old PHP trade register and TIV pages, e.g. /armstrade/page/values.php)
  now answers 301 to https://www.sipri.org/databases/armstransfers. The database interface is
  the single-page app at https://armstransfers.sipri.org/ (Svelte bundle /build/bundle.js).
- The app calls a JSON backend at https://atbackend.sipri.org. Signed-in staff use /api/v1;
  anonymous visitors use /api/p ("public"), with no cookie, session, token or login. The root
  answers 401, the /api/p endpoints answer anonymously:
  - GET /api/p/trades/getMaxYear -> plain text "2025" (newest published year).
  - POST /api/p/trades/import-export-csv/ with a JSON filter body -> {"bytes": "<base64 CSV>"}.
    This is what the "Import/Export values" page's "Export to CSV" button sends. The body is
    {"filters": [...], "logic": "AND"}; filters used here: "Year range 1" (value1/value2 =
    first/last year, 1950..max year), "summarize-by" = "country", "sortAlphabetically",
    "DeliveryType" = "delivered", "Status" = "0", plus "orderbyseller" for exports (default is
    by recipient). Full 1950-2025 range: about 63 KB (imports) and 30 KB (exports) of JSON.
  No robots.txt on armstransfers.sipri.org (404) or atbackend.sipri.org (401).
- CSV (ASCII, LF, no quoting): 8 note lines ("Volume of transfers of major arms", "Figures are
  in millions of SIPRI trend-indicator values (TIVs).", "A '0' indicates that the volume of
  deliveries is between 0 and 0.5 million SIPRI TIV. An empty field indicates that no deliveries
  have been identified.", "Source: SIPRI Arms Transfers Database (c) SIPRI.", "Data generated:
  <timestamp>"), a blank line, then the header "Recipient" (imports) or "Exports by" (exports),
  one column per year, then "1950-2025", "Percentage", "Sum total years", "Percentage of total".
  One row per recipient/supplier, names as SIPRI writes them: states, non-state actors marked
  "*" (e.g. "ANC (South Africa)*") and organisations marked "**" (e.g. "African Union**").
  The last row is "Total world import" / "Total world export". Cells: integers, "0 " (0-0.5 m
  TIV, note the trailing space) or empty (no deliveries identified).
- The country list (GET /api/p/countries/getAllCountriesTrimmed) gives SIPRI's own 2-3 letter
  codes, which are not ISO3 (Germany "FRG", South Korea "KOS", Czechoslovakia "CZE"), so no
  ISO3 is available from the source.
- Terms (https://www.sipri.org/about/terms-and-conditions, same as milex): "SIPRI data may be
  freely downloaded, cited and used for statistical or other analytical purposes provided that
  such use is in line with SIPRI's fair-use policy"; nothing forbids automated download. Fair use
  = non-commercial and reproducing less than 10 per cent of a published data set; commercial use
  (including "business advantage") needs a licence. The app itself says: "SIPRI retains copyright
  in all content from the SIPRI Arms Transfers Database. Use of the database must be
  non-commercial in nature and in line with SIPRI's fair-use policy." Attribution: 'Information
  from the Stockholm International Peace Research Institute (SIPRI) Arms Transfers Database,
  https://www.sipri.org/databases/armstransfers'.
- Fair use: every run copies the whole data set, well over the 10 per cent fair-use allowance,
  so running this source needs the user's own SIPRI licence or SIPRI's permission (the user
  provides licences, decision of 2026-11-26; see README "Data and licensing").
- Updated once a year (data to the most recent full calendar year); each release replaces all
  earlier data, so past years can be revised.

Design choices:
- Indicators tiv_imports and tiv_exports, unit "SIPRI TIV (millions)", one row per country per
  year; the range-sum and percentage columns are not imported. dataset = "SIPRI-AT".
- Country = the name as written (no ISO3 in the source); the total row is stored as "World".
  "0 " is stored as 0; an empty cell gives no row. A stored TIV of 0 therefore means "less
  than 0.5 million TIV" (deliveries of 0 to 0.5), not "no deliveries"; the indicator
  descriptions say so.
- Raw file: a zip with imports.csv and exports.csv, the decoded CSVs exactly as served. Each API
  response is streamed to a .part file first, then decoded.
- Any format surprise raises ValueError (a failed run, never a run that reads as removals): an
  empty file, a missing member, a header whose first cell is not "Recipient"/"Exports by" (also
  what an HTML page gives), no year columns, no data rows, or no "Total world ..." row (a
  truncated file).
- vintage = "SIPRI Arms Transfers Database (data to <newest year column>)".
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import json
import zipfile
from pathlib import Path

import httpx

from app.connectors.base import IndicatorMeta, ParseResult
from app.core.canonical import RawRow

API = "https://atbackend.sipri.org/api/p"
FIRST_YEAR = 1950
TIMEOUT = 180.0
DATASET = "SIPRI-AT"
UNIT = "SIPRI TIV (millions)"
# member name -> (indicator code, first header cell, total row label, filter to add)
MEMBERS = {
    "imports.csv": ("tiv_imports", "Recipient", "Total world import", None),
    "exports.csv": ("tiv_exports", "Exports by", "Total world export", "orderbyseller"),
}
INDICATORS = [
    IndicatorMeta(code="tiv_imports", name="Arms imports (SIPRI TIV)", unit=UNIT,
                  description="Volume of deliveries of major arms received, in millions of SIPRI TIV; "
                              "0 means less than 0.5 million"),
    IndicatorMeta(code="tiv_exports", name="Arms exports (SIPRI TIV)", unit=UNIT,
                  description="Volume of deliveries of major arms supplied, in millions of SIPRI TIV; "
                              "0 means less than 0.5 million"),
]


def _filter(field: str, value1: str = "", value2: str = "", condition: str = "") -> dict:
    return {"field": field, "oldField": "", "condition": condition,
            "value1": value1, "value2": value2, "listData": []}


def _body(last_year: int, extra: str | None) -> dict:
    filters = [_filter("Year range 1", str(FIRST_YEAR), str(last_year), "contains")]
    if extra:
        filters.append(_filter(extra))
    filters += [
        _filter("summarize-by", "country"),
        _filter("sortAlphabetically", "country"),
        _filter("DeliveryType", "delivered"),
        _filter("Status", "0"),
    ]
    return {"filters": filters, "logic": "AND"}


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


class SipriArmsTransfers:
    slug = "sipri-at"
    default_cron = "11 5 * * 2"  # weekly (Tue): the database is updated once a year
    attribution = ("Information from the Stockholm International Peace Research Institute "
                   "(SIPRI) Arms Transfers Database, https://www.sipri.org/databases/armstransfers")
    # A full ingest exceeds SIPRI's fair-use allowance: runs only once the user, who holds
    # the licence or permission, enables it (sync_sources creates it disabled).
    requires_licence = True
    name = "SIPRI Arms Transfers Database"
    area = "military"
    access = "url"
    raw_suffix = ".zip"

    def download(self, client: httpx.Client, dest: Path) -> None:
        try:
            self._download(client, dest)
        except httpx.TransportError as e:  # its text can carry the URL
            raise RuntimeError(f"SIPRI arms transfers request failed ({type(e).__name__})") \
                from None

    def _download(self, client: httpx.Client, dest: Path) -> None:
        r = client.get(f"{API}/trades/getMaxYear", timeout=TIMEOUT)
        r.raise_for_status()
        text = r.text.strip()
        if not text.isdigit() or not FIRST_YEAR < int(text) <= 2200:
            raise RuntimeError("SIPRI arms transfers API: unexpected max year response")
        last = int(text)
        tmp = dest.with_name(dest.name + ".part")
        part = dest.with_name(dest.name + ".resp.part")
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                for member, (_code, _head, _total, extra) in MEMBERS.items():
                    with client.stream("POST", f"{API}/trades/import-export-csv/",
                                       json=_body(last, extra), timeout=TIMEOUT) as resp:
                        resp.raise_for_status()
                        with part.open("wb") as f:
                            for chunk in resp.iter_bytes():
                                f.write(chunk)
                    z.writestr(member, self._csv_bytes(part, member))
            tmp.replace(dest)
        finally:
            part.unlink(missing_ok=True)
            tmp.unlink(missing_ok=True)

    @staticmethod
    def _csv_bytes(path: Path, member: str) -> bytes:
        try:
            with path.open("rb") as f:
                payload = json.load(f)
            return base64.b64decode(payload["bytes"], validate=True)
        except (ValueError, KeyError, TypeError, binascii.Error):
            # json.JSONDecodeError and UnicodeDecodeError are ValueErrors
            raise RuntimeError(
                f"SIPRI arms transfers API: response for {member} is not the expected JSON"
            ) from None

    def parse(self, raw: Path) -> ParseResult:
        if raw.stat().st_size == 0:
            raise ValueError("SIPRI arms transfers: empty raw file")
        rows: list[RawRow] = []
        newest = 0
        with zipfile.ZipFile(raw) as z:
            names = set(z.namelist())
            for member, (code, head, total, _extra) in MEMBERS.items():
                if member not in names:
                    raise ValueError(f"SIPRI arms transfers: {member} missing from raw file")
                got, years = self._csv(_decode(z.read(member)), member, code, head, total)
                rows.extend(got)
                newest = max(newest, max(years))
        return ParseResult(
            rows=rows, complete=True, indicators=list(INDICATORS),
            vintage=f"SIPRI Arms Transfers Database (data to {newest})",
        )

    @staticmethod
    def _csv(text: str, member: str, code: str, head: str, total: str):
        if not text.strip():
            raise ValueError(f"SIPRI arms transfers: {member} is empty")
        reader = csv.reader(io.StringIO(text))
        header: dict[int, int] | None = None
        out: list[RawRow] = []
        countries = 0
        saw_total = False
        for r in reader:
            if header is None:
                first = r[0].strip() if r else ""
                if first == head:
                    header = {i: int(c) for i, c in enumerate(r)
                              if i and c.strip().isdigit() and len(c.strip()) == 4}
                    if not header:
                        raise ValueError(f"SIPRI arms transfers: {member} header has no year columns")
                continue
            name = r[0].strip() if r else ""
            if not name:
                continue
            if name == total:
                country, saw_total = "World", True
            else:
                country = name
                countries += 1
            for i, year in header.items():
                v = r[i].strip() if i < len(r) else ""
                if not v:
                    continue
                try:
                    num = int(v)
                except ValueError:
                    try:
                        num = float(v)
                    except ValueError:
                        raise ValueError(
                            f"SIPRI arms transfers: {member} has a non-numeric value in column {year}"
                        ) from None
                out.append(RawRow(dataset=DATASET, indicator=code, country=country,
                                  period=str(year), value=num))
        if header is None:
            raise ValueError(f"SIPRI arms transfers: {member} has no header row starting with {head!r} (format changed?)")
        if not saw_total:
            raise ValueError(f"SIPRI arms transfers: {member} has no total row {total!r} (truncated?)")
        if not countries:
            raise ValueError(f"SIPRI arms transfers: {member} has no country rows")
        return out, set(header.values())
