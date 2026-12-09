"""Our World in Data (OWID): a curated list of grapher charts, one CSV per chart.

Verified 2026-12-02 on ourworldindata.org:
- Per chart: https://ourworldindata.org/grapher/<slug>.csv and <slug>.metadata.json, both
  with ``v=1&csvType=full&useColumnShortNames=true`` (the options the site's own download
  dialog uses). No key, no sign-in. Served by Cloudflare (text/csv, Last-Modified; 100 KB
  to a few MB per chart). An unknown slug answers 404 (JSON body); a renamed chart answers
  301 to its new slug (sometimes with view options in the query), which is followed while
  it stays on https://ourworldindata.org.
- <slug>.config.json: the grapher config; ``dimensions`` lists each variableId with its
  role (``y``, ``x``, ``size``, ``color``). Only y variables are imported, so scatter charts
  don't bring their companion columns (e.g. population on the extreme-poverty chart).
  Multi-dimensional charts (e.g. gini-coefficient-wb) answer 404 here; then every value
  column is kept.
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
  sharing policy", "JSTOR terms", "CC BY-NC-SA 3.0 IGO", "© International Monetary
  Fund"); the restrictive ones were seen with ``nonRedistributable: false``. Per column:
  - ``nonRedistributable`` true: the column is skipped (with a run warning);
  - any licence name with restrictive terms (NC, ND, SIPRI, ©/copyright, "terms",
    "policy"): skipped, with a run warning naming chart and column;
  - flag false otherwise: imported;
  - flag absent or not a bool: imported only if there are origins and every licence name
    is open (CC BY*, CC0, public domain); otherwise the chart fails as "licence unknown"
    (the run is incomplete, nothing is removed).
  A chart left with no column fails with the reason that removed them. Licence names go
  in the indicator description. DEFAULT_SERIES only holds charts whose origins are all
  CC BY, CC0 or CC BY 3.0 IGO.
- Errors: 429 and 5xx are retried once after Retry-After (seconds, at most 30; else
  RETRY_PAUSE). After that a 5xx fails only that chart; a 429 or a transport error fails
  the run.
- robots.txt allows everything (only a Sitemap line). Update cadence varies per chart
  (metadata nextUpdate; often yearly).
- DEFAULT_SERIES: each slug checked live (CSV and metadata 200, licences as above) on
  2026-12-02; economic, social, conflict/military and political charts, hence area
  "mixed" (spec §3).

Catalogue search and check (Claude assistant; connectors/search.py), verified live
2026-12-08:
- search: ``GET https://ourworldindata.org/api/search?q=<query>`` (the site's own search
  endpoint; not a documented API) answers ``{query, results: [{title, slug, variantName,
  source, type, url, ...}], nbHits, hitsPerPage: 20}``. Only ``type == "chart"`` results are
  kept; ``source`` goes in ``coverage``.
- check: ``<slug>.config.json`` (title); multi-dimensional charts answer 404 there, so a 404
  falls back to ``<slug>.metadata.json`` (``chart.title``); 404 on both means an unknown
  slug. A redirect (renamed chart) is reported, not followed. Nothing is fetched
  (``fetched`` False).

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
from app.connectors import search as lookup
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
_RESTRICTIVE = re.compile(r"\bNC\b|\bND\b|sipri|©|copyright|\bterms\b|\bpolicy\b", re.I)
_OPEN = re.compile(r"^\s*(CC[ -]?BY\b|CC0\b|public domain\b)", re.I)
RETRY_CAP = 30.0


class _SeriesFailed(Exception):
    """This chart can't be fetched; str(e) is the per-series reason."""


class Owid:
    slug = "owid"
    default_cron = "23 5 * * 0"  # weekly (Sun): charts update at their providers' pace
    name = "Our World in Data"
    area = "mixed"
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
    RETRY_PAUSE = 5.0  # seconds before the one retry of a 429/5xx without Retry-After

    # --- catalogue search and check (assistant) ---------------------------------------------

    def search(self, client: httpx.Client, query: str, key=None) -> list[dict]:
        body = lookup.get_json(client, "https://ourworldindata.org/api/search",
                               params={"q": query})
        out = []
        results = body.get("results")
        if not isinstance(results, list):
            raise ValueError("OWID search answer without results")
        for r in results:
            if not isinstance(r, dict) or r.get("type") != "chart":
                continue
            slug = str(r.get("slug") or "")
            if not _SLUG.match(slug):
                continue
            name = str(r.get("title") or slug)
            if r.get("variantName"):
                name += f" ({r['variantName']})"
            out.append(lookup.entry(slug, name, None, r.get("source")))
        return out[:lookup.MAX_RESULTS]

    def check(self, client: httpx.Client, series_id: str, key=None) -> dict:
        if not _SLUG.match(series_id):
            return lookup.not_found("malformed id")
        for suffix in (".config.json", ".metadata.json"):
            resp = lookup.get(client, f"{SITE}/{quote(series_id, safe='')}{suffix}")
            if resp.is_redirect:
                return lookup.not_found("chart was renamed (redirect)")
            if resp.status_code == 404:
                continue
            body = lookup.json_body(resp, dict)
            chart = body if suffix == ".config.json" else body.get("chart")
            title = chart.get("title") if isinstance(chart, dict) else None
            return lookup.checked(title, None, None, fetched=False)
        return lookup.not_found("unknown id")

    # --- download ------------------------------------------------------------------------

    def download(self, client: httpx.Client, dest: Path, series: list[str]) -> None:
        charts: dict[str, dict] = {}
        failed: dict[str, str] = {}
        self._licences: dict[int, dict] = {}  # per run, by variable id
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
        wanted: list[tuple[str, dict, int]] = []
        for short, c in cols.items():
            if not isinstance(c, dict) or c.get("type") not in VALUE_TYPES:
                continue
            vid = c.get("owidVariableId")
            if not isinstance(vid, int) or isinstance(vid, bool):
                raise _SeriesFailed(f"column {short[:30]} has no variable id")
            wanted.append((short, c, vid))
        ys = self._y_variables(client, slug)
        if ys is not None:
            wanted = [w for w in wanted if w[2] in ys]
        out: list[dict] = []
        skipped: list[dict] = []
        for short, c, vid in wanted:
            licences, problem = self._licence(client, vid)
            if problem is not None:
                skipped.append({"short": short, "reason": problem})
                continue
            out.append({"short": short, "title": c.get("titleShort") or c.get("titleLong"),
                        "unit": c.get("unit") or None, "citation": c.get("citationShort"),
                        "updated": c.get("lastUpdated"), "licences": licences})
        if not out:
            if not skipped:
                raise _SeriesFailed("no data columns")
            causes = {k["reason"].split(":", 1)[0] for k in skipped}
            raise _SeriesFailed(causes.pop() if len(causes) == 1 else "no usable columns ("
                                + ", ".join(sorted(causes)) + ")")
        return {"title": chart.get("title"), "columns": out, "skipped": skipped}

    def _y_variables(self, client: httpx.Client, slug: str) -> set[int] | None:
        """The chart's y variable ids from its config, or None (keep every column) when the
        chart has no config (404, multi-dimensional charts) or its config has no usable y
        dimensions. An HTML or non-JSON answer is an error page: the chart fails."""
        try:
            config = self._json(client, self._url(slug, "config.json"), None,
                                not_found="no config")
        except _SeriesFailed as e:
            if str(e) == "no config":
                return None
            raise
        dims = config.get("dimensions")
        if not isinstance(dims, list):
            return None
        ys = {d["variableId"] for d in dims if isinstance(d, dict) and d.get("property") == "y"
              and isinstance(d.get("variableId"), int)}
        return ys or None

    def _licence(self, client: httpx.Client, vid: int) -> tuple[list[str], str | None]:
        """(licence names, None) for a usable column, or (names, skip reason). Raises
        _SeriesFailed("licence unknown") when the flag is missing and the licences aren't
        all open."""
        if vid not in self._licences:
            try:
                self._licences[vid] = self._json(client, f"{API}/{vid}.metadata.json", None,
                                                 not_found="HTTP 404")
            except _SeriesFailed as e:
                raise _SeriesFailed(f"licence check failed ({e})") from None
        full = self._licences[vid]
        names = sorted({str(o["license"]["name"]).strip()
                        for o in full.get("origins") or []
                        if isinstance(o, dict) and isinstance(o.get("license"), dict)
                        and o["license"].get("name")})
        flag = full.get("nonRedistributable")
        if flag is True:
            return names, "not redistributable"
        restrictive = [n for n in names if _RESTRICTIVE.search(n)]
        if restrictive:
            return names, "restrictive licence: " + ", ".join(restrictive)
        if flag is not False:
            origins = full.get("origins")
            every_named = isinstance(origins, list) and bool(origins) and all(
                isinstance(o, dict) and isinstance(o.get("license"), dict)
                and o["license"].get("name") for o in origins)
            if not (every_named and all(_OPEN.match(n) for n in names)):
                raise _SeriesFailed("licence unknown")
        return names, None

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
        b"". A 429 or 5xx is retried once. Raises _SeriesFailed for this chart,
        RuntimeError for the whole run."""
        retried = False
        hops = 0
        while True:
            if self.PAUSE:
                time.sleep(self.PAUSE)
            try:
                with client.stream("GET", url, params=params, headers=HEADERS,
                                   follow_redirects=False) as resp:
                    status = resp.status_code
                    if status in (301, 302, 303, 307, 308):
                        hops += 1
                        if hops > MAX_REDIRECTS:
                            raise _SeriesFailed("too many redirects")
                        url = urljoin(str(resp.url), resp.headers.get("location", ""))
                        params = None  # the Location carries the query
                        parts = urlsplit(url)
                        if parts.scheme != "https" or parts.hostname not in HOSTS:
                            raise _SeriesFailed("redirect off site")
                        continue
                    if status == 429 or status >= 500:
                        if not retried:
                            retried = True
                            wait = _retry_after(resp.headers.get("retry-after"),
                                                self.RETRY_PAUSE)
                        elif status == 429:
                            raise RuntimeError(f"OWID HTTP {status}")
                        else:
                            raise _SeriesFailed(f"HTTP {status}")
                    elif status == 404:
                        raise _SeriesFailed(not_found)
                    elif status != 200:
                        raise _SeriesFailed(f"HTTP {status}")
                    elif dest is None:
                        return resp.read()
                    else:
                        with open(dest, "wb") as f:
                            for chunk in resp.iter_bytes(1 << 20):
                                f.write(chunk)
                        return b""
            except httpx.HTTPError as e:
                raise RuntimeError(f"OWID request failed ({type(e).__name__})") from None
            time.sleep(wait)

    # --- parse ---------------------------------------------------------------------------

    def parse(self, raw: Path) -> ParseResult:
        """Validates one chart at a time; rows are read again, chart by chart, from the zip
        as they are consumed, so at most one chart's CSV is in memory."""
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
            members = set(z.namelist())
            plans: list[tuple[str, str, list[tuple[int, str]], int, int]] = []
            metas: list[IndicatorMeta] = []
            updated: list[str] = []
            warnings: list[str] = []
            for slug in series:
                if slug in failed:
                    continue
                entry = manifest["charts"].get(slug)
                if not isinstance(entry, dict) or entry.get("member") not in members:
                    failed[slug] = "missing from raw file"
                    continue
                text = _member_text(z, entry["member"])
                try:
                    cols, code_i, period_i = _plan(text, entry["columns"])
                except _SeriesFailed as e:
                    failed[slug] = str(e)
                    continue
                if next(_rows(slug, text, cols, code_i, period_i), None) is None:
                    failed[slug] = "no rows"
                    continue
                plans.append((slug, entry["member"], cols, code_i, period_i))
                metas.extend(_meta(slug, entry))
                updated += [str(c["updated"]) for c in entry["columns"] if c.get("updated")]
                warnings += [f"{slug}: column {k['short']} skipped ({k['reason']})"
                             for k in entry.get("skipped") or []]

        result = ParseResult(
            rows=_all_rows(Path(raw), plans),
            complete=True,
            indicators=metas,
            vintage=f"Our World in Data (latest update {max(updated)})" if updated else None,
            warnings=warnings,
        )
        return curated.apply_series_failures(result, failed, series)


def _member_text(z: zipfile.ZipFile, member: str) -> str:
    return z.read(member).decode("utf-8-sig", errors="replace")


def _all_rows(raw: Path, plans: list) -> Iterator[RawRow]:
    with zipfile.ZipFile(raw) as z:
        for slug, member, cols, code_i, period_i in plans:
            yield from _rows(slug, _member_text(z, member), cols, code_i, period_i)


def _retry_after(value: str | None, default: float) -> float:
    try:
        wait = float(value) if value is not None else default
    except ValueError:  # an HTTP date: use the default
        wait = default
    return min(max(wait, 0.0), RETRY_CAP)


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
