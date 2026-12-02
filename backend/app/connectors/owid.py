"""Our World in Data (OWID): a curated list of grapher charts, one CSV per chart.

Verified 2026-12-02 on ourworldindata.org:
- Per chart: https://ourworldindata.org/grapher/<slug>.csv and <slug>.metadata.json, both
  with ``v=1&csvType=full&useColumnShortNames=true`` (the options the site's own download
  dialog uses). No key, no sign-in. Served by Cloudflare (text/csv, Last-Modified; 100 KB
  to a few MB per chart). An unknown slug answers 404 (JSON body); a renamed chart answers
  301 to its new slug (sometimes with view options in the query), which is followed while
  it stays on https://ourworldindata.org.
- CSV with short column names: ``entity,code,year,<column short names...>`` (``day``
  instead of ``year`` for daily charts). ``code`` is ISO3 for countries; OWID's own codes
  are ``OWID_*`` (OWID_WRL World, OWID_KOS Kosovo, income groups OWID_HIC..., historical
  states OWID_USS, OWID_GDR...); other aggregates carry source codes (``UCDP_AFR``) or no
  code ("Africa (UN)", "China (urban)").
- metadata.json: ``chart`` (title, citation) and ``columns`` keyed by short name with
  titleShort/titleLong, unit, type (Numeric, Integer, Ordinal; Continent etc. for the
  colour column ``owid_region``), owidVariableId, lastUpdated, citationShort.
- Licences: OWID's own data and charts are CC BY 4.0, but most data comes from third
  parties under their own terms (OWID FAQ, "Can I reuse or republish your data?"). The
  per-indicator metadata https://api.ourworldindata.org/v1/indicators/<id>.metadata.json
  carries ``nonRedistributable`` and ``origins[].license.name`` (e.g. "CC BY 4.0", "CC0",
  "CC BY 3.0 IGO", but also "SIPRI Terms and Conditions", "World Happiness Report - Data
  sharing policy", "CC BY-NC-SA 3.0 IGO", "© International Monetary Fund"). The connector
  reads it for every column: a non-redistributable column is skipped (a chart with only
  such columns fails as "not redistributable"), and the licence names go in the
  indicator's description. DEFAULT_SERIES only holds charts whose origins are all CC BY,
  CC0 or CC BY 3.0 IGO.
- robots.txt allows everything (only a Sitemap line). Update cadence varies per chart
  (metadata nextUpdate; often yearly).
- DEFAULT_SERIES: each slug checked live (CSV and metadata 200, licences as above) on
  2026-12-02; economic, social, conflict/military and political charts.

Rows: dataset = chart slug; indicator = "<slug>:<column short name>" (several charts share
columns such as population_historical, and an indicator code must belong to one series);
country = ISO3 from ``code``; OWID_WRL is kept as "World" and OWID_KOS becomes XKX; other
aggregates and entities without an ISO3 code are dropped. Period = year (or day).
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import httpx

from app.connectors import curated
from app.connectors.base import IndicatorMeta, ParseResult
from app.core.canonical import RawRow

SITE = "https://ourworldindata.org/grapher"
API = "https://api.ourworldindata.org/v1/indicators"
HOSTS = ("ourworldindata.org", "api.ourworldindata.org")
CSV_PARAMS = {"v": "1", "csvType": "full", "useColumnShortNames": "true"}
HEADERS = {"User-Agent": "KPI-Monitor/1.0"}
FORMAT = "kpi-owid-1"
VALUE_TYPES = {"Numeric", "Integer", "Ordinal"}
SPECIAL_CODES = {"OWID_WRL": "World", "OWID_KOS": "XKX"}
MAX_REDIRECTS = 5
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_ISO3 = re.compile(r"^[A-Z]{3}$")


class _SeriesFailed(Exception):
    """This chart can't be fetched; str(e) is the per-series reason."""


class Owid:
    slug = "owid"
    name = "Our World in Data"
    area = "social"
    access = "url"
    raw_suffix = ".zip"
    attribution = ("Source: Our World in Data (CC BY 4.0) and the original data providers "
                   "named on each chart")
    DEFAULT_SERIES: tuple[str, ...] = (
        # economic
        "gdp-per-capita-worldbank",
        "gdp-worldbank",
        "inflation-of-consumer-prices",
        "unemployment-rate",
        "trade-as-share-of-gdp",
        "share-of-population-in-extreme-poverty",
        "gini-coefficient-wb",
        # social
        "population",
        "life-expectancy-unwpp",
        "children-per-woman-un",
        "human-development-index",
        "prevalence-of-undernourishment",
        "share-of-the-population-with-access-to-electricity",
        "share-of-individuals-using-the-internet",
        "share-of-population-urban",
        "co-emissions-per-capita",
        # military and conflict
        "armed-forces-personnel",
        "deaths-in-armed-conflicts",
        "refugee-population-by-country-or-territory-of-origin",
        "nuclear-warhead-stockpiles",
        "number-of-nuclear-weapons-tests",
        # political
        "electoral-democracy-index",
        "liberal-democracy-index",
        "human-rights-index-vdem",
        "share-of-women-in-parliament",
    )
    PAUSE = 0.5  # seconds before each request

    # --- download ------------------------------------------------------------------------

    def download(self, client: httpx.Client, dest: Path, series: list[str]) -> None:
        charts: dict[str, dict] = {}
        failed: dict[str, str] = {}
        part = dest.with_name(dest.name + ".part")
        try:
            with tempfile.TemporaryDirectory(dir=dest.parent) as tmp, \
                    zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
                for n, slug in enumerate(series):
                    member = f"charts/{n:03d}.csv"
                    try:
                        columns = self._columns(client, slug)
                        csv_path = Path(tmp) / "chart.csv"
                        self._fetch(client, self._url(slug, "csv"), CSV_PARAMS, csv_path)
                    except _SeriesFailed as e:
                        failed[slug] = str(e)
                        continue
                    z.write(csv_path, member)
                    csv_path.unlink()
                    charts[slug] = {"member": member, **columns}
                z.writestr("manifest.json", json.dumps({
                    "format": FORMAT, "series": list(series), "charts": charts,
                    "failed": failed}, ensure_ascii=False))
            os.replace(part, dest)
        finally:
            part.unlink(missing_ok=True)

    @staticmethod
    def _url(slug: str, ext: str) -> str:
        if not _SLUG.match(slug):
            raise _SeriesFailed("not a chart slug")
        return f"{SITE}/{quote(slug, safe='')}.{ext}"

    def _columns(self, client: httpx.Client, slug: str) -> dict:
        meta = self._json(client, self._url(slug, "metadata.json"), CSV_PARAMS)
        cols = meta.get("columns")
        chart = meta.get("chart") if isinstance(meta.get("chart"), dict) else {}
        if not isinstance(cols, dict):
            raise _SeriesFailed("metadata without columns")
        out: list[dict] = []
        skipped = 0
        for short, c in cols.items():
            if not isinstance(c, dict) or c.get("type") not in VALUE_TYPES:
                continue
            vid = c.get("owidVariableId")
            if not isinstance(vid, int) or isinstance(vid, bool):
                raise _SeriesFailed(f"column {short[:30]} has no variable id")
            try:
                full = self._json(client, f"{API}/{vid}.metadata.json", None,
                                  not_found="HTTP 404")
            except _SeriesFailed as e:
                raise _SeriesFailed(f"licence check failed ({e})") from None
            if full.get("nonRedistributable") is not False:
                skipped += 1
                continue
            licences = sorted({str(o["license"]["name"]).strip()
                               for o in full.get("origins") or []
                               if isinstance(o, dict) and isinstance(o.get("license"), dict)
                               and o["license"].get("name")})
            out.append({"short": short, "title": c.get("titleShort") or c.get("titleLong"),
                        "unit": c.get("unit") or None, "citation": c.get("citationShort"),
                        "updated": c.get("lastUpdated"), "licences": licences})
        if not out:
            raise _SeriesFailed("not redistributable" if skipped else "no data columns")
        return {"title": chart.get("title"), "columns": out}

    def _json(self, client: httpx.Client, url: str, params: dict | None,
              not_found: str = "unknown chart") -> dict:
        data = self._fetch(client, url, params, None, not_found)
        if data.lstrip()[:1] == b"<":
            raise _SeriesFailed("HTML page, not JSON")
        try:
            body = json.loads(data)
        except ValueError:
            raise _SeriesFailed("not JSON") from None
        if not isinstance(body, dict):
            raise _SeriesFailed("not a JSON object")
        return body

    def _fetch(self, client: httpx.Client, url: str, params: dict | None,
               dest: Path | None, not_found: str = "unknown chart") -> bytes:
        """GET following on-site redirects. With dest, streams the body there and returns
        b"". Raises _SeriesFailed for this chart, RuntimeError for the whole run."""
        for _ in range(MAX_REDIRECTS + 1):
            if self.PAUSE:
                time.sleep(self.PAUSE)
            try:
                with client.stream("GET", url, params=params, headers=HEADERS,
                                   follow_redirects=False) as resp:
                    status = resp.status_code
                    if status in (301, 302, 303, 307, 308):
                        url = urljoin(str(resp.url), resp.headers.get("location", ""))
                        params = None  # the Location carries the query
                        parts = urlsplit(url)
                        if parts.scheme != "https" or parts.hostname not in HOSTS:
                            raise _SeriesFailed("redirect off site")
                        continue
                    if status == 404:
                        raise _SeriesFailed(not_found)
                    if status == 429 or status >= 500:
                        raise RuntimeError(f"OWID HTTP {status}")
                    if status != 200:
                        raise _SeriesFailed(f"HTTP {status}")
                    if dest is None:
                        return resp.read()
                    with open(dest, "wb") as f:
                        for chunk in resp.iter_bytes(1 << 20):
                            f.write(chunk)
                    return b""
            except httpx.HTTPError as e:
                raise RuntimeError(f"OWID request failed ({type(e).__name__})") from None
        raise _SeriesFailed("too many redirects")

    # --- parse ---------------------------------------------------------------------------

    def parse(self, raw: Path) -> ParseResult:
        try:
            z = zipfile.ZipFile(raw)
        except zipfile.BadZipFile:
            raise ValueError("not an OWID raw file (not a zip)") from None
        with z:
            try:
                manifest = json.loads(z.read("manifest.json"))
            except (KeyError, ValueError):
                raise ValueError("not an OWID raw file (no manifest)") from None
            if not (isinstance(manifest, dict) and manifest.get("format") == FORMAT
                    and isinstance(manifest.get("series"), list)
                    and isinstance(manifest.get("charts"), dict)
                    and isinstance(manifest.get("failed"), dict)):
                raise ValueError("not an OWID raw file (bad manifest)")
            series = [str(s) for s in manifest["series"]]
            failed = {str(k): str(v) for k, v in manifest["failed"].items()}
            texts: dict[str, str] = {}
            for slug in series:
                entry = manifest["charts"].get(slug)
                if slug in failed:
                    continue
                if not isinstance(entry, dict) or entry.get("member") not in z.namelist():
                    failed[slug] = "missing from raw file"
                    continue
                texts[slug] = z.read(entry["member"]).decode("utf-8-sig", errors="replace")

        plans: list[tuple[str, list[tuple[int, str]], int, int, str]] = []
        metas: list[IndicatorMeta] = []
        updated: list[str] = []
        for slug in series:
            if slug not in texts:
                continue
            entry = manifest["charts"][slug]
            try:
                cols, code_i, period_i = _plan(texts[slug], entry["columns"])
            except _SeriesFailed as e:
                failed[slug] = str(e)
                continue
            if not any(True for _ in _rows(slug, texts[slug], cols, code_i, period_i)):
                failed[slug] = "no rows"
                continue
            plans.append((slug, cols, code_i, period_i, texts[slug]))
            metas.extend(_meta(slug, entry))
            updated += [str(c["updated"]) for c in entry["columns"] if c.get("updated")]

        result = ParseResult(
            rows=(r for p in plans for r in _rows(p[0], p[4], p[1], p[2], p[3])),
            complete=True,
            indicators=metas,
            vintage=f"Our World in Data (latest update {max(updated)})" if updated else None,
        )
        return curated.apply_series_failures(result, failed, series)


def _plan(text: str, columns: list[dict]) -> tuple[list[tuple[int, str]], int, int]:
    if text.lstrip()[:1] == "<":
        raise _SeriesFailed("HTML page, not CSV")
    header = [h.strip() for h in next(csv.reader(io.StringIO(text)), [])]
    if "code" not in header or not ({"year", "day"} & set(header)):
        raise _SeriesFailed("CSV lacks code or year column")
    cols: list[tuple[int, str]] = []
    for c in columns:
        short = str(c["short"])
        if short not in header:
            raise _SeriesFailed(f"column {short[:30]} missing")
        cols.append((header.index(short), short))
    period_i = header.index("year") if "year" in header else header.index("day")
    return cols, header.index("code"), period_i


def _country(code: str) -> str | None:
    code = code.strip()
    if code in SPECIAL_CODES:
        return SPECIAL_CODES[code]
    return code if _ISO3.match(code) else None


def _rows(slug: str, text: str, cols: list[tuple[int, str]], code_i: int,
          period_i: int) -> Iterator[RawRow]:
    reader = csv.reader(io.StringIO(text))
    next(reader, None)
    for row in reader:
        if len(row) <= max(code_i, period_i):
            continue
        country = _country(row[code_i])
        period = row[period_i].strip()
        if country is None or not period:
            continue
        for i, short in cols:
            value = row[i].strip() if i < len(row) else ""
            if value:
                yield RawRow(dataset=slug, indicator=f"{slug}:{short}", country=country,
                             period=period, value=value)


def _meta(slug: str, entry: dict) -> list[IndicatorMeta]:
    chart = str(entry.get("title") or slug)
    out = []
    for c in entry["columns"]:
        title = str(c.get("title") or c["short"])
        name = chart if title == chart else f"{chart}: {title}"
        desc = [str(c["citation"])] if c.get("citation") else []
        if c.get("licences"):
            desc.append("licence: " + ", ".join(c["licences"]))
        desc.append(f"ourworldindata.org/grapher/{slug}")
        out.append(IndicatorMeta(code=f"{slug}:{c['short']}", name=name, unit=c.get("unit"),
                                 description="; ".join(desc)))
    return out
