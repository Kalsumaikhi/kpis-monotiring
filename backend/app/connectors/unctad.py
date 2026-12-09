"""UNCTADstat (UNCTAD Data Hub) bulk files, curated reports (Plan 3b Task 5).

Verified 2026-12-02 (live requests):
- unctadstat.unctad.org redirects (302) to /EN/Index.html, the "UNCTAD Data Hub". The data
  centre (/datacentre/) is an Angular app whose backend is https://unctadstat-api.unctad.org.
- UNCTADstat has no SDMX endpoint. Its query API (unctadstat-user-api.unctad.org,
  ``/{report}/cur/Facts``) needs a registered ClientId and ClientSecret (401 without), so it is
  not used. The public, sign-in-free route is the data centre's "bulk download" button:
  - ``GET /api/reportMetadata/{report}/bulkDownloadFiles``: JSON list of
    ``{fileId, fileName, fileBlobName, fileSize}``; an unknown report gives ``[]`` (HTTP 200).
  - ``GET /api/reportMetadata/{report}/titleAndPublicationDate``: ``{title, publicationDate}``
    (HTTP 204 for an unknown report).
  - ``GET /bulkdownload/{report}/{fileBlobName}``: ``application/octet-stream``, a 7z archive
    (``US_GDPTotal.csv.7z``) holding one UTF-8 CSV. A missing file is HTTP 400 with JSON
    ``{"Error": "bulk file not available ..."}``. No size or rate limit is documented; the
    connector waits ``delay`` (1 s) between reports.
  The 7z files use LZMA2 with a plain header; ``app/connectors/sevenzip.py`` reads them with the
  standard library (no new dependency) and fails clearly on anything else.
- CSV layout (one row per period x economy x other dimensions): the first column is the period
  (``Year`` "2024", ``Quarter`` "2025Q01", ``Period`` "2005Q01"), then code columns each followed
  by a ``<name> Label`` column (``Economy``, ``Flow``, ``Category``, ...), then one column per
  measure, each followed by ``<measure> Footnote`` and ``<measure> Missing value``. An empty
  measure cell (with a "Not applicable" / "No value reported" note) means no value.
- ``Economy`` is UNCTAD's code: M49 for countries (3 digits, e.g. 276 Germany), 4 digits for
  groupings (0000 World, 5100 Africa, 1400 Developing economies, ...). Countries are mapped to
  ISO3 with ``app/connectors/m49.py``; groupings and former states (810 USSR, 200
  Czechoslovakia, 412 Kosovo, ...) keep UNCTAD's code. Reports without an ``Economy`` column
  (bilateral or flag/owner tables such as US.FleetBeneficialOwners, US.Tariff) are rejected
  as a series failure: this source is country-level.
- Terms (Data Hub "About" > Terms of use, and FAQ): "All materials provided on this website
  are copyrighted under the Creative Commons Attribution 3.0 IGO license. All data and
  metadata provided on the UNCTAD Data Hub may be copied freely, duplicated and further
  distributed provided that United Nations Trade and Development Data Hub is cited as the
  source." Nothing forbids automated download; robots.txt (unctadstat.unctad.org) only blocks
  Drupal admin and search paths, and unctadstat-api.unctad.org serves bulk files to anyone.
- Update cadence: per report (publication dates in 2026 range from March to November);
  checked weekly by default (default_cron): a full check is about 3.1M values.
- Politeness: on the first 429 the check stops asking: that report fails as "HTTP 429" and
  every later one as "rate limited (skipped)" (an incomplete run), as for OECD. Each bulk
  file is capped at MAX_DOWNLOAD (500 MB); a bigger one fails its report.

Catalogue search and check (Claude assistant; connectors/search.py), verified live
2026-12-08:
- search: ``GET /api/datacenter`` (what the data centre's menu reads; about 600 KB) is a
  folder tree ``[{id, title, reports: [{name, title, category, keywords, notes, ...}],
  subFolders: [...]}]`` holding 99 reports; ``name`` is the report id (``US.GDPTotal``).
  Filtered locally: every query word in the title, keywords, category or name.
- check: the report file list ``/api/reportMetadata/{report}/bulkDownloadFiles`` (``[]`` for
  an unknown report), then ``titleAndPublicationDate`` for its title. The file name ("From
  1970 to 2025") gives the latest period; nothing is downloaded (``fetched`` False).

Series id (user-editable) = UNCTADstat report name, e.g. ``US.GDPTotal``.
Rows: dataset = report, indicator = ``<report>|<measure column>``, dims = the other code
columns (``Flow``, ``Category``, ...), period = the first column's code.
"""

from __future__ import annotations

import csv
import json
import re
import tempfile
import time
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from app.connectors import curated
from app.connectors import search as lookup
from app.connectors.base import IndicatorMeta, ParseResult
from app.connectors.m49 import M49_TO_ISO3
from app.connectors.sevenzip import SIGNATURE, extract_single
from app.core.canonical import RawRow

API = "https://unctadstat-api.unctad.org"
HEADERS = {"User-Agent": "KPI-Monitor/1.0"}
MANIFEST = "manifest.json"
_REPORT = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,99}")
_BLOB = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,199}")
_CHUNK = 1 << 20
ECONOMY = "Economy"
MAX_DOWNLOAD = 500 << 20  # bytes per bulk 7z file (the largest default is a few MB)
RATE_LIMITED = "rate limited (skipped)"
MAX_UNPACKED = 2 << 30  # bytes per decompressed bulk file (largest default: about 150 MB)

DEFAULT_SERIES: tuple[str, ...] = (
    "US.GDPTotal",                    # GDP total and per capita, annual
    "US.GDPComponent",                # GDP by expenditure and by sector
    "US.PopTotal",                    # population total, growth, urban share
    "US.Cpi_A",                       # consumer price index, annual
    "US.TradeMerchTotal",             # merchandise trade
    "US.TradeMerchBalance",           # merchandise trade balance
    "US.MerchVolumeQuarterly",        # merchandise trade volume, quarterly
    "US.TermsOfTrade",                # trade core indices
    "US.ConcentDiversIndices",        # export/import concentration and diversification
    "US.TotAndComServicesQuarterly",  # services trade by main category, quarterly
    "US.DigitallyDeliverableServices",
    "US.FdiFlowsStock",               # FDI inward/outward flows and stock
    "US.Remittances",                 # personal remittances
    "US.PCI",                         # Productive Capacities Index
    "US.LSCI",                        # liner shipping connectivity, quarterly
    "US.MerchantFleet",               # fleet by flag of registration
    "US.SeaborneTrade",               # seaborne trade by cargo type
    "US.ContPortThroughput",          # container port throughput
    "US.ShipBuilding",
    "US.ShipScrapping",
)


def _get_json(client: httpx.Client, url: str):
    """(json, None) or (None, reason)."""
    try:
        resp = client.get(url, headers=HEADERS, follow_redirects=True)
    except httpx.HTTPError as e:
        return None, type(e).__name__
    if resp.status_code == 204:
        return None, "unknown id"
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
    try:
        return resp.json(), None
    except ValueError:
        return None, "unexpected metadata"


def _download_file(client: httpx.Client, url: str, part: Path) -> str | None:
    try:
        with client.stream("GET", url, headers=HEADERS, follow_redirects=True) as resp:
            if resp.status_code != 200:
                return f"HTTP {resp.status_code}"
            size = 0
            with open(part, "wb") as f:
                for chunk in resp.iter_bytes(_CHUNK):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:
                        return f"download larger than {MAX_DOWNLOAD // 2**20} MB"
                    f.write(chunk)
    except httpx.HTTPError as e:
        return type(e).__name__
    with open(part, "rb") as f:
        if f.read(len(SIGNATURE)) != SIGNATURE:
            return "not a 7z file (HTML or other content)"
    return None


@dataclass
class _Layout:
    time: int
    economy: int
    dims: list[tuple[str, int]]
    measures: list[tuple[str, int]]
    width: int


def _layout(header: list[str]) -> _Layout:
    """Classify every column; one that fits no role raises (a format change fails the series
    instead of being silently ignored)."""
    h = [c.lstrip("\ufeff") for c in header]
    if ECONOMY not in h:
        raise ValueError("no Economy column (not a country-level report)")
    if not h or h[0] == ECONOMY:
        raise ValueError("no period column")
    names = set(h)
    dims = [(c, i) for i, c in enumerate(h) if i > 0 and c != ECONOMY and f"{c} Label" in names]
    measures = [(c, i) for i, c in enumerate(h) if f"{c} Footnote" in names
                or f"{c} Missing value" in names]
    if not measures:
        raise ValueError("no measure columns")
    known = {h[0], f"{h[0]} Label", ECONOMY, f"{ECONOMY} Label"}
    known |= {c for c, _ in dims} | {f"{c} Label" for c, _ in dims}
    for c, _ in measures:
        known |= {c, f"{c} Footnote", f"{c} Missing value"}
    extra = [c for c in h if c not in known]
    if extra:
        raise ValueError(f"unexpected column {extra[0][:40]!r}")
    return _Layout(time=0, economy=h.index(ECONOMY), dims=dims, measures=measures, width=len(h))


def _records(path: Path) -> tuple[_Layout, Iterator[list[str]]]:
    f = open(path, newline="", encoding="utf-8-sig")
    reader = csv.reader(f)
    try:
        header = next(reader)
        lay = _layout(header)
    except StopIteration:
        f.close()
        raise ValueError("empty CSV") from None
    except csv.Error as e:
        f.close()
        raise ValueError(f"CSV header: {e}") from None
    except ValueError:
        f.close()
        raise

    def gen() -> Iterator[list[str]]:
        line = 1
        with f:
            try:
                for line, rec in enumerate(reader, 2):
                    if not rec:
                        continue
                    if len(rec) != lay.width:
                        raise ValueError(f"CSV line {line} has {len(rec)} fields, "
                                         f"expected {lay.width}")
                    yield rec
            except csv.Error as e:  # e.g. a field over the csv module's size limit
                raise ValueError(f"CSV after line {line}: {e}") from None

    return lay, gen()


def _extract(z: zipfile.ZipFile, member: str, work: Path, n: int) -> Path:
    """Decompress one raw-file member into ``work`` (once per parse); the CSV path."""
    src, out = work / f"{n}.7z", work / f"{n}.csv"
    try:
        with z.open(member) as fin, open(src, "wb") as fout:
            while chunk := fin.read(_CHUNK):
                fout.write(chunk)
        extract_single(src, out, max_size=MAX_UNPACKED)
    except ValueError:
        out.unlink(missing_ok=True)
        raise
    finally:
        src.unlink(missing_ok=True)
    return out


def _country(code: str) -> str:
    return M49_TO_ISO3.get(code, code)


class Unctad:
    slug = "unctad"
    name = "UNCTADstat (UNCTAD Data Hub)"
    attribution = "Source: United Nations Trade and Development Data Hub (UNCTADstat), " \
                  "CC BY 3.0 IGO"
    area = "economic"
    access = "url"
    raw_suffix = ".zip"
    DEFAULT_SERIES = DEFAULT_SERIES
    delay = 1.0  # seconds between reports
    default_cron = "29 4 * * 2"  # weekly: reports are republished at most every few weeks

    # --- catalogue search and check (assistant) ---------------------------------------------

    def search(self, client: httpx.Client, query: str, key=None) -> list[dict]:
        ws = lookup.words(query)
        out: list[dict] = []
        seen: set[str] = set()
        stack = list(lookup.cached(("unctad", "datacenter"), lookup.CATALOGUE_TTL,
                                   lambda: lookup.get_json(client, f"{API}/api/datacenter",
                                                           expect=list)))
        while stack and len(out) < lookup.MAX_RESULTS:
            folder = stack.pop(0)
            if not isinstance(folder, dict):
                continue
            for r in folder.get("reports") or []:
                name = r.get("name") if isinstance(r, dict) else None
                if not name or name in seen or not _REPORT.fullmatch(str(name)):
                    continue
                if lookup.matches(ws, r.get("title"), r.get("keywords"), r.get("category"),
                                  name):
                    seen.add(name)
                    out.append(lookup.entry(name, r.get("title")))
            stack.extend(folder.get("subFolders") or [])
        return out[:lookup.MAX_RESULTS]

    def check(self, client: httpx.Client, series_id: str, key=None) -> dict:
        if not _REPORT.fullmatch(series_id):
            return lookup.not_found("malformed id")
        base = f"{API}/api/reportMetadata/{quote(series_id, safe='')}"
        files = lookup.get_json(client, f"{base}/bulkDownloadFiles", expect=list)
        if not files:
            return lookup.not_found("unknown id")
        meta = lookup.get_json(client, f"{base}/titleAndPublicationDate", missing=(204,))
        names = " ".join(str(f.get("fileName") or "") for f in files if isinstance(f, dict))
        years = re.findall(r"\bto (\d{4})\b", names)  # "From 1970 to 2025"
        return lookup.checked((meta or {}).get("title"), max(years, default=None), None,
                              fetched=False)

    def download(self, client: httpx.Client, dest: Path, series: list[str]) -> None:
        failed: dict[str, str] = {}
        reports: dict[str, dict] = {}
        part = dest.with_name(dest.name + ".part")
        try:
            with zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED) as z:
                limited = False
                for i, s in enumerate(series):
                    if limited:  # one 429: don't keep hitting a source that is blocking us
                        failed[s] = RATE_LIMITED
                        continue
                    if i and self.delay:
                        time.sleep(self.delay)
                    reason, info = self._fetch(client, s, i, part, z)
                    limited = reason == "HTTP 429"
                    if reason:
                        failed[s] = reason
                    else:
                        reports[s] = info
                z.writestr(MANIFEST, json.dumps(
                    {"series": list(series), "failed": failed, "reports": reports}, indent=1))
        finally:
            part.unlink(missing_ok=True)

    def _fetch(self, client, s, i, part, z) -> tuple[str | None, dict]:
        if not _REPORT.fullmatch(s):
            return "malformed id", {}
        rq = quote(s, safe="")
        files, reason = _get_json(client, f"{API}/api/reportMetadata/{rq}/bulkDownloadFiles")
        if reason:
            return reason, {}
        if not isinstance(files, list):
            return "unexpected metadata", {}
        if not files:
            return "unknown id", {}
        blobs = [f.get("fileBlobName") if isinstance(f, dict) else None for f in files]
        if not all(isinstance(b, str) and _BLOB.fullmatch(b) for b in blobs):
            return "unexpected metadata", {}
        meta, _ = _get_json(client, f"{API}/api/reportMetadata/{rq}/titleAndPublicationDate")
        meta = meta if isinstance(meta, dict) else {}
        members: list[str] = []
        for j, blob in enumerate(blobs):
            reason = _download_file(client, f"{API}/bulkdownload/{rq}/{quote(blob, safe='')}",
                                    part)
            if reason:
                return reason, {}
            name = f"{i:03d}_{j}.7z"
            z.write(part, name)  # a failed later file leaves an unused member; parse skips it
            members.append(name)
        title = meta.get("title")
        published = meta.get("publicationDate")
        return None, {"title": title if isinstance(title, str) else None,
                      "published": published if isinstance(published, str) else None,
                      "members": members}

    def parse(self, raw: Path) -> ParseResult:
        # Each member is decompressed once into a work directory that lives until the rows
        # have been read (the scan and the rows both use it); it is removed at the end of the
        # rows, on any error here, or when the result is dropped unread.
        work = tempfile.TemporaryDirectory(prefix="unctad-")
        try:
            result = self._parse(raw, Path(work.name), work)
        except BaseException:
            work.cleanup()
            raise
        return result

    def _parse(self, raw: Path, workdir: Path, work) -> ParseResult:
        with zipfile.ZipFile(raw) as z:
            if MANIFEST not in z.namelist():
                raise ValueError("UNCTAD raw file has no manifest")
            manifest = json.loads(z.read(MANIFEST))
            series: list[str] = manifest["series"]
            failed: dict[str, str] = dict(manifest["failed"])
            reports: dict[str, dict] = manifest["reports"]
            names = set(z.namelist())
            ok: dict[str, list[Path]] = {}
            metas: list[IndicatorMeta] = []
            n = 0
            for s in series:
                if s in failed:
                    continue
                info = reports.get(s) or {}
                members = info.get("members") or []
                if not members or not set(members) <= names:
                    failed[s] = "missing from raw file"
                    continue
                paths: list[Path] = []
                try:
                    for m in members:
                        n += 1
                        paths.append(_extract(z, m, workdir, n))
                    measures, count = self._scan(paths)
                except ValueError as e:
                    for p in paths:
                        p.unlink(missing_ok=True)
                    failed[s] = str(e)
                    continue
                if not count:
                    failed[s] = "no observations"
                    continue
                ok[s] = paths
                title = info.get("title") or s
                desc = f"UNCTADstat report {s}"
                if info.get("published"):
                    desc += f" (published {info['published'][:10]})"
                metas += [IndicatorMeta(code=f"{s}|{m}", name=f"{title}: {m}", unit=m,
                                        description=desc) for m in measures]
        result = ParseResult(rows=self._rows(ok, work), complete=True, indicators=metas)
        return curated.apply_series_failures(result, failed, series)

    @staticmethod
    def _scan(paths: list[Path]) -> tuple[list[str], int]:
        """Measures with at least one value (first-seen order) and the value count; a full
        pass that checks every line, so a malformed file fails before any row is used."""
        seen: dict[str, None] = {}
        count = 0
        for path in paths:
            lay, recs = _records(path)
            for rec in recs:
                for name, i in lay.measures:
                    if rec[i].strip():
                        seen.setdefault(name)
                        count += 1
        return list(seen), count

    @staticmethod
    def _rows(ok: dict[str, list[Path]], work) -> Iterator[RawRow]:
        try:
            for s, paths in ok.items():
                for path in paths:
                    lay, recs = _records(path)
                    for rec in recs:
                        country = _country(rec[lay.economy])
                        period = rec[lay.time]
                        dims = {c: rec[i] for c, i in lay.dims}
                        for name, i in lay.measures:
                            value = rec[i].strip()
                            if value:
                                yield RawRow(dataset=s, indicator=f"{s}|{name}",
                                             country=country, period=period, value=value,
                                             dims=dims)
        finally:
            work.cleanup()
