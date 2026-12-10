"""OECD Data Explorer, SDMX REST API (curated dataflows; Plan 3b Task 5).

Verified 2026-11-28 to 2026-12-02 (live requests):
- Endpoint: ``https://sdmx.oecd.org/public/rest/data/{AGENCY},{DSD@DF}[,{VERSION}]/{KEY}``.
  No key, sign-in or cookie needed (Cloudflare sets a ``__cf_bm`` cookie but does not require
  it). The version may be left out (latest is served), so the defaults below omit it and keep
  working when the OECD bumps a version. The ``,`` and ``@`` of the dataflow ref may be
  percent-encoded (they are here, since series ids are user-editable).
- ``?format=csvfile`` returns SDMX-CSV 1.0 (``application/vnd.sdmx.data+csv``, ASCII/UTF-8,
  CRLF): ``DATAFLOW``, the dimensions in DSD order (TIME_PERIOD last), ``OBS_VALUE``, then the
  attributes. REF_AREA is ISO3 for countries (aggregates such as OECD, EA20, G20 keep their
  codes) and is not always the first dimension (QNA puts FREQ and ADJUSTMENT first).
  ``csvfilewithlabels`` (SDMX-CSV 2.0 with label columns) is about three times larger, so it
  is not used. The shared reader is ``app/connectors/sdmx.py``.
- KEY is the dot-separated dimension filter (``+`` = or, empty = any); ``all`` = everything.
- Errors: an unknown dataflow is HTTP 404 with the text "Could not find Dataflow and/or DSD
  related with this data request"; a key that matches nothing is 404 "NoResultsFound" (or
  "NoRecordsFound"). Both are series failures here (the run is incomplete, nothing removed).
- Rate limit: the OECD API best-practice page (oecd.org data explainer "API rate limiting",
  Nov 2024; read via search results, the page itself is behind a Cloudflare challenge) caps
  anonymous use at 60 data downloads per hour, with temporary blocks beyond that; an older copy
  says 20 queries per minute. No rate headers are sent. So the connector makes one request per
  series, waits ``delay`` (4 s) between them, and on the first 429 it stops: that series
  fails as "HTTP 429" and every later one as "rate limited (skipped)" (an incomplete run).
  Checked weekly by default (default_cron). Twenty default
  series stay well under 60/hour; avoid running the source many times within one hour.
- Size: whole dataflows can be hundreds of MB (DF_KEI 460 MB, DF_RSOECD 650 MB with labels),
  so the defaults carry key filters for headline country-level series: about 110 MB and
  1.1 M observations in total. Each response is streamed to disk.
- Terms (oecd.org/termsandconditions and the Open by default policy, July 2024): OECD data
  may be extracted, downloaded, copied and reused, including commercially, with credit to the
  OECD; content published since July 2024 is CC BY 4.0 by default. Third-party data inside a
  dataset may carry its own terms. Nothing forbids automated API access, which the OECD
  documents for developers. robots.txt: sdmx.oecd.org has none (404).
- Update cadence: per dataflow (monthly CLI/CPI/unemployment, quarterly QNA, annual others).
- Not used: attributes other than UNIT_MULT (OBS_STATUS, DECIMALS, BASE_PER, ...).

Catalogue search and check (Claude assistant; connectors/search.py), verified live
2026-12-08:
- search: ``GET /dataflow/all/all/latest?detail=allstubs`` with Accept
  ``application/vnd.sdmx.structure+json; version=1.0``: ``data.dataflows`` lists 1555 flows
  (``agencyID``, ``id``, ``name``, ``version``), about 1.7 MB (without ``allstubs`` about
  6 MB). Filtered locally: every query word in the name or id. The id proposed is
  ``AGENCY,DSD@DF`` without a version, like the defaults.
- check: ``GET /dataflow/{agency}/{DSD@DF}/{version|latest}`` (the ``@`` may be
  percent-encoded; an unknown flow is 404 "No Results Found"), then one filtered
  ``/data/...?format=csvfile&lastNObservations=1`` (the last observation of each matching
  series; a key matching nothing is 404 "NoRecordsFound"). The latest TIME_PERIOD and one
  of its values are reported.

Series id (user-editable): ``AGENCY,DSD@DF[,VERSION][/KEY]``, e.g.
``OECD.SDD.STES,DSD_STES@DF_CLI/.M.LI+BCICP+CCICP......``. A dataflow ref that does not
resolve is reported as a failed series.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import httpx

from app.connectors import curated, sdmx
from app.connectors import search as lookup
from app.connectors.base import IndicatorMeta, ParseResult
from app.core.canonical import RawRow

BASE = "https://sdmx.oecd.org/public/rest"
HEADERS = {"User-Agent": "KPI-Monitor/1.0", "Accept": "application/vnd.sdmx.data+csv"}
MANIFEST = "manifest.json"
_REF = re.compile(r"[A-Za-z0-9_.\-]+,[A-Za-z0-9_.@\-]+(?:,[0-9][0-9.]*)?")
_KEY = re.compile(r"[A-Za-z0-9_+.*@\-]*")
_CHUNK = 1 << 20
RATE_LIMITED = "rate limited (skipped)"
STRUCTURE = {"Accept": "application/vnd.sdmx.structure+json; version=1.0"}

DEFAULT_SERIES: tuple[str, ...] = (
    # national accounts
    "OECD.SDD.NAD,DSD_NAMAIN1@DF_QNA_EXPENDITURE_GROWTH_OECD/Q.....B1GQ.......",
    "OECD.SDD.NAD,DSD_NAMAIN10@DF_TABLE1_EXPENDITURE_HCPC",
    "OECD.SDD.NAD,DSD_NAAG@DF_NAAG_I",
    # prices, labour, short-term indicators, financial markets
    "OECD.SDD.TPS,DSD_PRICES@DF_PRICES_ALL/.M.N.CPI.._T.N.",
    "OECD.SDD.TPS,DSD_LFS@DF_IALFS_UNE_M/....Y._T.Y_GE15..M",
    "OECD.SDD.TPS,DSD_LFS@DF_IALFS_EMP_WAP_Q/....Y._T.Y15T64..Q",
    "OECD.SDD.STES,DSD_STES@DF_CLI/.M.LI+BCICP+CCICP......",
    "OECD.SDD.STES,DSD_STES@DF_FINMARK/.M.IRLT+IR3TIB+CC+SHARE......",
    "OECD.ECO.MPD,DSD_AN_HOUSE_PRICES@DF_HOUSE_PRICES",
    # public finance
    "OECD.CTP.TPS,DSD_REV_COMP_OECD@DF_RSOECD/..S13._T._T.PT_B1GQ+USD.A",
    "OECD.GOV.GIP,DSD_GOV@DF_GOV_PF_YU",
    # trade, balance of payments, investment
    "OECD.SDD.TPS,DSD_BOP@DF_BOP/.....A.USD_EXC.",
    "OECD.SDD.TPS,DSD_IMTS@DF_IMTS/.W...A...",
    "OECD.SDD.TPS,DSD_BOP@DF_TIS/.W.S+SC+SD+SF+SG+SH+SI+SJ+SK...A.USD_EXC.",
    "OECD.DAF.INV,DSD_FDI@DF_FDI_AGGR_SUMM/..USD_EXC+PT_B1GQ.........A.",
    # population, income distribution, environment, science
    "OECD.ELS.SAE,DSD_POPULATION@DF_POP_HIST/..._T._T.",
    "OECD.ELS.SAE,DSD_POPULATION@DF_POP_PROJ/..._T._T.",
    "OECD.WISE.INE,DSD_WISE_IDD@DF_IDD",
    "OECD.ENV.EPI,DSD_AIR_GHG@DF_AIR_GHG/.A.GHG._T+T_LULU.",
    "OECD.STI.STP,DSD_MSTI@DF_MSTI",
)


def split_id(series: str) -> tuple[str, str]:
    """(dataflow ref, key) of a series id; ValueError for a malformed id."""
    ref, _, key = series.partition("/")
    if not _REF.fullmatch(ref) or not _KEY.fullmatch(key) or ".." in ref or key in (".", ".."):
        raise ValueError("malformed id")
    return ref, key or "all"


def _error_reason(status: int, body: bytes) -> str:
    if status == 404:
        if b"Could not find" in body:
            return "unknown id"
        if b"NoResultsFound" in body or b"NoRecordsFound" in body:
            return "no data for this key"
    return f"HTTP {status}"


def _fetch(client: httpx.Client, series: str, part: Path) -> str | None:
    """Stream one series to ``part``; returns a failure reason, or None when it is stored."""
    try:
        ref, key = split_id(series)
    except ValueError:
        return "malformed id"
    url = f"{BASE}/data/{quote(ref, safe='')}/{quote(key, safe='+')}"
    try:
        with client.stream("GET", url, params={"format": "csvfile"}, headers=HEADERS,
                           follow_redirects=True) as resp:
            if resp.status_code != 200:
                body = b""
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > 4096:
                        break
                return _error_reason(resp.status_code, body)
            with open(part, "wb") as f:
                for chunk in resp.iter_bytes(_CHUNK):
                    f.write(chunk)
    except httpx.HTTPError as e:
        return type(e).__name__
    with open(part, "rb") as f:
        start = f.read(64).lstrip(b"\xef\xbb\xbf")
    if not (start.startswith(b"DATAFLOW,") or start.startswith(b"STRUCTURE,")):
        return "not SDMX-CSV (HTML or other content)"
    return None


class Oecd:
    slug = "oecd"
    name = "OECD Data Explorer"
    attribution = "Source: OECD Data Explorer (sdmx.oecd.org), reused with credit to the OECD"
    area = "economic"
    access = "api"
    raw_suffix = ".zip"
    DEFAULT_SERIES = DEFAULT_SERIES
    delay = 4.0  # seconds between requests (OECD rate limit)
    default_cron = "13 5 * * 4"  # weekly: 20 downloads a check; most flows update monthly

    def download(self, client: httpx.Client, dest: Path, series: list[str]) -> None:
        failed: dict[str, str] = {}
        members: dict[str, str] = {}
        part = dest.with_name(dest.name + ".part")
        try:
            with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
                limited = False
                for i, s in enumerate(series):
                    if limited:  # one 429: don't keep hitting a source that is blocking us
                        failed[s] = RATE_LIMITED
                        continue
                    if i and self.delay:
                        time.sleep(self.delay)
                    reason = _fetch(client, s, part)
                    limited = reason == "HTTP 429"
                    if reason:
                        failed[s] = reason
                        continue
                    members[s] = f"{i:03d}.csv"
                    z.write(part, members[s])
                z.writestr(MANIFEST, json.dumps(
                    {"series": list(series), "failed": failed, "members": members},
                    indent=1))
        finally:
            part.unlink(missing_ok=True)

    # --- catalogue search and check (assistant) ---------------------------------------------

    def search(self, client: httpx.Client, query: str, key=None) -> list[dict]:
        # _flows validates the shape before anything is cached
        flows = lookup.cached(("oecd", "dataflows"), lookup.CATALOGUE_TTL, lambda: _flows(
            lookup.get_json(client, f"{BASE}/dataflow/all/all/latest",
                            params={"detail": "allstubs"}, headers=STRUCTURE)))
        ws = lookup.words(query)
        out = []
        for f in flows:
            if not isinstance(f, dict) or not f.get("agencyID") or not f.get("id"):
                continue
            ref = f"{f['agencyID']},{f['id']}"
            if lookup.matches(ws, f.get("name"), ref):
                out.append(lookup.entry(ref, f.get("name")))
                if len(out) == lookup.MAX_RESULTS:
                    break
        return out

    def check(self, client: httpx.Client, series_id: str, key=None) -> dict:
        try:
            ref, key_filter = split_id(series_id)
        except ValueError:
            return lookup.not_found("malformed id")
        agency, flow, *version = ref.split(",")
        body = lookup.get_json(client, "/".join((
            f"{BASE}/dataflow", quote(agency, safe=""), quote(flow, safe=""),
            quote(version[0] if version else "latest", safe=""))), headers=STRUCTURE,
            missing=(404,))
        if body is None:
            return lookup.not_found("unknown id")
        flows = _flows(body)
        name = flows[0].get("name") if flows else None
        if key_filter == "all":  # a bare dataflow: the metadata confirms it, no data request
            return lookup.checked(name, None, None, fetched=False)
        url = f"{BASE}/data/{quote(ref, safe='')}/{quote(key_filter, safe='+')}"
        resp = lookup.get(client, url,
                          params={"format": "csvfile", "lastNObservations": 1},
                          headers={"Accept": HEADERS["Accept"]})
        if resp.status_code == 404:
            return lookup.not_found(_error_reason(404, resp.content[:4096]), name)
        resp.raise_for_status()
        latest: tuple[str, str] | None = None
        for row in csv.DictReader(io.StringIO(resp.content.decode("utf-8-sig"))):
            period, value = row.get("TIME_PERIOD") or "", row.get("OBS_VALUE") or ""
            if period and (latest is None or period > latest[0]):
                latest = (period, value)
        if latest is None:
            return lookup.not_found("no observations", name)
        return lookup.checked(name, latest[0], latest[1] or None)

    def parse(self, raw: Path) -> ParseResult:
        with zipfile.ZipFile(raw) as z:
            if MANIFEST not in z.namelist():
                raise ValueError("OECD raw file has no manifest")
            manifest = json.loads(z.read(MANIFEST))
            series: list[str] = manifest["series"]
            failed: dict[str, str] = dict(manifest["failed"])
            members: dict[str, str] = manifest["members"]
            ok: list[str] = []
            metas: list[IndicatorMeta] = []
            for s in series:
                if s in failed:
                    continue
                if members.get(s) not in z.namelist():
                    failed[s] = "missing from raw file"
                    continue
                try:
                    with z.open(members[s]) as f:
                        codes = sdmx.indicator_codes(_text(f), s)
                except (ValueError, UnicodeDecodeError) as e:
                    failed[s] = str(e)
                    continue
                if not codes:
                    failed[s] = "no observations"
                    continue
                ok.append(s)
                flow = split_id(s)[0].split(",")[1].split("@")[-1]
                metas += [IndicatorMeta(code=c, name=f"{flow} {c[len(s) + 1:]}".strip(),
                                        description=f"OECD dataflow {s}") for c in codes]
        result = ParseResult(rows=self._rows(raw, ok, members), complete=True,
                             indicators=metas)
        return curated.apply_series_failures(result, failed, series)

    def _rows(self, raw: Path, ok: list[str], members: dict[str, str]) -> Iterator[RawRow]:
        with zipfile.ZipFile(raw) as z:
            for s in ok:
                with z.open(members[s]) as f:
                    yield from sdmx.rows(_text(f), s)


def _flows(body: dict) -> list[dict]:
    """The dataflow entries of an SDMX-JSON structure message (ValueError if malformed)."""
    data = body.get("data")
    flows = data.get("dataflows") if isinstance(data, dict) else None
    if not isinstance(flows, list):
        raise ValueError("SDMX structure message without data.dataflows")
    return [f for f in flows if isinstance(f, dict)]


def _text(f) -> io.TextIOWrapper:
    return io.TextIOWrapper(f, encoding="utf-8-sig", newline="")
