"""World Happiness Report (WHR): the yearly "Data for Figure 2.1" workbook.

Verified 2026-12-02 (and re-checked 2026-12-07) on worldhappiness.report:
- The official data page https://www.worldhappiness.report/data-sharing/ ("Data Sharing";
  the apex host worldhappiness.report answers 301 to www) links the Figure 2.1 data of
  every edition on files.worldhappiness.report. The file name carries the edition and
  sometimes a revision: WHR26_Data_Figure_2.1.xlsx (Last-Modified 2026-03-18, 134 KB),
  WHR25_Data_Figure_2.1v3.xlsx, WHR24_Data_Figure_2.1.xls (older editions are .xls). So the
  connector reads the page on every run and takes the link with the highest edition number;
  only https links on the WHR hosts are followed, and every redirect hop is checked again.
  Source.config["url"] (PATCH /api/sources/whr {"url": ...}) overrides the discovery, under
  the same host rule. No key, no sign-in; robots.txt on both hosts is "Allow: /".
- Terms: the data page says "The data we present in Figure 2.1 are available to download for
  free" (three-year averages of life evaluation from 2012 on, their 95% confidence
  intervals, and the contributions of the six explanatory factors). No open licence is
  stated; the underlying Gallup World Poll data is proprietary and other Gallup data is
  available only on request or by subscription. Cite the report (Helliwell, Layard, Sachs,
  De Neve, Aknin & Wang (Eds.), World Happiness Report 2026, University of Oxford: Wellbeing
  Research Centre).
- Update cadence: once a year, with the report (March).
- Workbook: one sheet, "Data for Figure 2.1 (2011–2025)" (the years change). Header row:
  Year, Rank, Country name, Life evaluation (3-year average), Lower whisker, Upper whisker,
  Explained by: Log GDP per capita, ... Social support, ... Healthy life expectancy,
  ... Freedom to make life choices, ... Generosity, ... Perceptions of corruption,
  Dystopia + residual (same in WHR25). One row per country and year (2011-2025, no 2013;
  about 2,100 rows); Year is the last year of the three-year window. Numbers are floats;
  empty cells mean no value (2018 has only the life evaluation). Countries are named only
  (no codes); names change over time ("Swaziland" up to 2020, "Eswatini" from 2021).

Rows: dataset "WHR", period = year, 11 indicators. Country = ISO3 from WHR_ISO3 (Kosovo is
XKX); "North Cyprus" and "Somaliland Region" have no ISO3 code and keep their names; any
other unknown name is kept as written with a warning.
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

import httpx
import openpyxl

from app.connectors.base import IndicatorMeta, ParseResult
from app.core.canonical import RawRow

DATA_PAGE = "https://www.worldhappiness.report/data-sharing/"
HOSTS = ("files.worldhappiness.report", "www.worldhappiness.report", "worldhappiness.report")
HEADERS = {"User-Agent": "KPI-Monitor/1.0"}
MAX_REDIRECTS = 5
MAX_URL = 500
MAX_FILE = 50 * 1024 * 1024  # the workbook is about 135 KB
MAX_PAGE = 5 * 1024 * 1024  # the data page is about 60 KB
SHEET_PREFIX = "Data for Figure 2.1"
_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
_FILE = re.compile(r"^WHR(\d{2})_Data_Figure_2\.1(?:[ _-]?v(\d+))?[^/]*\.(xlsx|xls)$", re.I)
_EDITION = re.compile(r"WHR(\d{2})", re.I)

YEAR_COL = "Year"
COUNTRY_COL = "Country name"
# header text -> (code, name, unit)
COLUMNS = {
    "Life evaluation (3-year average)": (
        "life_evaluation", "Life evaluation (Cantril ladder, 3-year average)", "0-10 scale"),
    "Lower whisker": (
        "life_evaluation_lower", "Life evaluation: lower bound of the 95% confidence interval",
        "0-10 scale"),
    "Upper whisker": (
        "life_evaluation_upper", "Life evaluation: upper bound of the 95% confidence interval",
        "0-10 scale"),
    "Rank": ("rank", "Happiness ranking (by life evaluation)", None),
    "Explained by: Log GDP per capita": (
        "explained_gdp", "Life evaluation explained by log GDP per capita", "points"),
    "Explained by: Social support": (
        "explained_social_support", "Life evaluation explained by social support", "points"),
    "Explained by: Healthy life expectancy": (
        "explained_healthy_life_expectancy",
        "Life evaluation explained by healthy life expectancy", "points"),
    "Explained by: Freedom to make life choices": (
        "explained_freedom", "Life evaluation explained by freedom to make life choices",
        "points"),
    "Explained by: Generosity": (
        "explained_generosity", "Life evaluation explained by generosity", "points"),
    "Explained by: Perceptions of corruption": (
        "explained_corruption", "Life evaluation explained by perceptions of corruption",
        "points"),
    "Dystopia + residual": (
        "dystopia_residual", "Dystopia plus residual", "points"),
}

# No ISO 3166 code: stored by name, without a warning.
NO_ISO3 = {"North Cyprus", "Somaliland Region"}

# WHR country names (WHR26 figure data, 2011-2025) -> ISO3.
WHR_ISO3 = {
    "Afghanistan": "AFG", "Albania": "ALB", "Algeria": "DZA", "Angola": "AGO",
    "Argentina": "ARG", "Armenia": "ARM", "Australia": "AUS", "Austria": "AUT",
    "Azerbaijan": "AZE", "Bahrain": "BHR", "Bangladesh": "BGD", "Belarus": "BLR",
    "Belgium": "BEL", "Belize": "BLZ", "Benin": "BEN", "Bhutan": "BTN", "Bolivia": "BOL",
    "Bosnia and Herzegovina": "BIH", "Botswana": "BWA", "Brazil": "BRA", "Bulgaria": "BGR",
    "Burkina Faso": "BFA", "Burundi": "BDI", "Cambodia": "KHM", "Cameroon": "CMR",
    "Canada": "CAN", "Central African Republic": "CAF", "Chad": "TCD", "Chile": "CHL",
    "China": "CHN", "Colombia": "COL", "Comoros": "COM", "Congo": "COG",
    "Costa Rica": "CRI", "Croatia": "HRV", "Cuba": "CUB", "Cyprus": "CYP", "Czechia": "CZE",
    "Côte d’Ivoire": "CIV", "DR Congo": "COD", "Denmark": "DNK", "Djibouti": "DJI",
    "Dominican Republic": "DOM", "Ecuador": "ECU", "Egypt": "EGY", "El Salvador": "SLV",
    "Estonia": "EST", "Eswatini": "SWZ", "Ethiopia": "ETH", "Finland": "FIN",
    "France": "FRA", "Gabon": "GAB", "Gambia": "GMB", "Georgia": "GEO", "Germany": "DEU",
    "Ghana": "GHA", "Greece": "GRC", "Guatemala": "GTM", "Guinea": "GIN", "Guyana": "GUY",
    "Haiti": "HTI", "Honduras": "HND", "Hong Kong SAR of China": "HKG", "Hungary": "HUN",
    "Iceland": "ISL", "India": "IND", "Indonesia": "IDN", "Iran": "IRN", "Iraq": "IRQ",
    "Ireland": "IRL", "Israel": "ISR", "Italy": "ITA", "Jamaica": "JAM", "Japan": "JPN",
    "Jordan": "JOR", "Kazakhstan": "KAZ", "Kenya": "KEN", "Kosovo": "XKX", "Kuwait": "KWT",
    "Kyrgyzstan": "KGZ", "Lao PDR": "LAO", "Latvia": "LVA", "Lebanon": "LBN",
    "Lesotho": "LSO", "Liberia": "LBR", "Libya": "LBY", "Lithuania": "LTU",
    "Luxembourg": "LUX", "Madagascar": "MDG", "Malawi": "MWI", "Malaysia": "MYS",
    "Maldives": "MDV", "Mali": "MLI", "Malta": "MLT", "Mauritania": "MRT",
    "Mauritius": "MUS", "Mexico": "MEX", "Mongolia": "MNG", "Montenegro": "MNE",
    "Morocco": "MAR", "Mozambique": "MOZ", "Myanmar": "MMR", "Namibia": "NAM",
    "Nepal": "NPL", "Netherlands": "NLD", "New Zealand": "NZL", "Nicaragua": "NIC",
    "Niger": "NER", "Nigeria": "NGA", "North Macedonia": "MKD", "Norway": "NOR",
    "Oman": "OMN", "Pakistan": "PAK", "Panama": "PAN", "Paraguay": "PRY", "Peru": "PER",
    "Philippines": "PHL", "Poland": "POL", "Portugal": "PRT", "Puerto Rico": "PRI",
    "Qatar": "QAT", "Republic of Korea": "KOR", "Republic of Moldova": "MDA",
    "Romania": "ROU", "Russian Federation": "RUS", "Rwanda": "RWA", "Saudi Arabia": "SAU",
    "Senegal": "SEN", "Serbia": "SRB", "Sierra Leone": "SLE", "Singapore": "SGP",
    "Slovakia": "SVK", "Slovenia": "SVN", "Somalia": "SOM", "South Africa": "ZAF",
    "South Sudan": "SSD", "Spain": "ESP", "Sri Lanka": "LKA", "State of Palestine": "PSE",
    "Sudan": "SDN", "Suriname": "SUR", "Swaziland": "SWZ", "Sweden": "SWE",
    "Switzerland": "CHE", "Syria": "SYR", "Taiwan Province of China": "TWN",
    "Tajikistan": "TJK", "Tanzania": "TZA", "Thailand": "THA", "Togo": "TGO",
    "Trinidad and Tobago": "TTO", "Tunisia": "TUN", "Turkmenistan": "TKM", "Türkiye": "TUR",
    "Uganda": "UGA", "Ukraine": "UKR", "United Arab Emirates": "ARE",
    "United Kingdom": "GBR", "United States": "USA", "Uruguay": "URY", "Uzbekistan": "UZB",
    "Venezuela": "VEN", "Viet Nam": "VNM", "Yemen": "YEM", "Zambia": "ZMB",
    "Zimbabwe": "ZWE",
}


class Whr:
    slug = "whr"
    name = "World Happiness Report"
    area = "social"
    access = "url"
    raw_suffix = ".zip"
    default_cron = "41 4 * * 1"  # weekly; the file changes once a year
    takes_config = True  # config["url"] overrides the link found on the data page
    attribution = ("Source: World Happiness Report (Helliwell, Layard, Sachs, De Neve, Aknin "
                   "& Wang, eds.), data for Figure 2.1, based on the Gallup World Poll")
    # No open licence and proprietary Gallup data underneath: runs only once the user enables
    # it (sync_sources creates it disabled).
    requires_licence = True

    # --- download ------------------------------------------------------------------------

    @staticmethod
    def validate_override_url(url) -> str:
        """The download link a user may set: https on a WHR host, no userinfo or port.
        Raises ValueError with a message fit for an API error."""
        msg = ("the link must be an https link on files.worldhappiness.report or "
               "worldhappiness.report")
        if not isinstance(url, str) or not url or len(url) > MAX_URL \
                or not all(33 <= ord(c) < 127 for c in url):
            raise ValueError(msg)
        if not _on_site(url):
            raise ValueError(msg)
        return url

    def download(self, client: httpx.Client, dest: Path, config: dict | None = None) -> None:
        override = (config or {}).get("url")
        if override:
            url = self.validate_override_url(override)
        else:
            url = _latest_link(_get_text(client, DATA_PAGE), DATA_PAGE)
        part = dest.with_name(dest.name + ".part")
        tmp = dest.with_name(dest.name + ".member")
        try:
            _stream(client, url, tmp)
            with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(tmp, "figure.xlsx")
                z.writestr("source.json", json.dumps(
                    {"file": PurePosixPath(urlsplit(url).path).name}))
            os.replace(part, dest)
        finally:
            tmp.unlink(missing_ok=True)
            part.unlink(missing_ok=True)

    # --- parse ---------------------------------------------------------------------------

    def parse(self, raw: Path) -> ParseResult:
        with zipfile.ZipFile(raw) as z:
            names = set(z.namelist())
            for n in ("figure.xlsx", "source.json"):
                if n not in names:
                    raise ValueError(f"WHR raw zip lacks {n}")
            for n in ("figure.xlsx", "source.json"):
                if z.getinfo(n).file_size > MAX_FILE:
                    raise ValueError(f"WHR raw zip member {n} is larger than "
                                     f"{MAX_FILE // 2**20} MB")
            source = json.loads(z.read("source.json"))
            data = z.read("figure.xlsx")
        table = _sheet_rows(data)
        header = [_norm(h) for h in table[0]] if table else []
        missing = [c for c in (YEAR_COL, COUNTRY_COL, *COLUMNS) if c not in header]
        if missing:
            raise ValueError(f"WHR figure data lacks columns: {missing}")
        known = {YEAR_COL, COUNTRY_COL, *COLUMNS}
        extra = [h for h in header if h and h not in known]
        warnings = [f"unknown columns ignored: {', '.join(extra)}"] if extra else []

        y_i, c_i = header.index(YEAR_COL), header.index(COUNTRY_COL)
        cols = [(header.index(h), h, code) for h, (code, _, _) in COLUMNS.items()]
        rows: list[RawRow] = []
        seen: set[tuple[str, str]] = set()
        unmatched: set[str] = set()
        for n, r in enumerate(table[1:], start=2):
            cells = list(r) + [None] * (len(header) - len(r))
            if all(v is None or (isinstance(v, str) and not v.strip()) for v in cells):
                continue
            year = _year(cells[y_i], n)
            name = cells[c_i].strip() if isinstance(cells[c_i], str) else ""
            if not name:
                raise ValueError(f"WHR figure data row {n} has no country name")
            country = WHR_ISO3.get(name)
            if country is None:
                country = name
                if name not in NO_ISO3:
                    unmatched.add(name)
            if (country, year) in seen:
                raise ValueError(f"WHR figure data lists {country} for {year} twice")
            seen.add((country, year))
            for i, head, code in cols:
                v = cells[i]
                if v is None or (isinstance(v, str) and not v.strip()):
                    continue
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError(f"WHR figure data row {n}, column {head!r}: the value is "
                                     "not a number")
                rows.append(RawRow(dataset="WHR", indicator=code, country=country,
                                   period=year, value=v))
        if not rows:
            raise ValueError("WHR figure data has no data rows")
        if unmatched:
            warnings.append("countries without an ISO3 code (kept by name): "
                            + ", ".join(sorted(unmatched)))
        return ParseResult(
            rows=rows,
            complete=True,
            indicators=[IndicatorMeta(code=code, name=name, unit=unit)
                        for code, name, unit in COLUMNS.values()],
            vintage=_vintage(str(source.get("file") or "")),
            warnings=warnings,
        )


# --- helpers ---------------------------------------------------------------------------------


def _on_site(url: str) -> bool:
    if not url or not all(33 <= ord(c) < 127 for c in url):
        return False
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return False
    return (p.scheme == "https" and p.hostname in HOSTS and port is None
            and p.username is None and p.password is None)


def _latest_link(page: str, base: str) -> str:
    best: tuple[tuple[int, bool, int], str] | None = None
    for href in _HREF.findall(page):
        url = urljoin(base, html.unescape(href).strip())
        if not _on_site(url):
            continue
        m = _FILE.match(PurePosixPath(urlsplit(url).path).name)
        if not m:
            continue
        # highest edition; then .xlsx over .xls; then the highest revision (v2, v3; none is
        # 0); then the first link on the page
        key = (int(m.group(1)), m.group(3).lower() == "xlsx", int(m.group(2) or 0))
        if best is None or key > best[0]:
            best = (key, url)
    if best is None:
        raise ValueError("the WHR data page has no link to the Figure 2.1 data")
    if not best[0][1]:
        raise ValueError(f"the latest WHR Figure 2.1 data (WHR{best[0][0]:02d}) is an .xls "
                         "file; only .xlsx can be read")
    return best[1]


def _send(client: httpx.Client, url: str) -> httpx.Response:
    """GET with redirects followed by hand: every hop must stay https on a WHR host.
    Returns an open streaming response with status 200; the caller closes it."""
    for _ in range(MAX_REDIRECTS + 1):
        try:
            resp = client.send(client.build_request("GET", url, headers=HEADERS),
                               stream=True, follow_redirects=False)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise RuntimeError(f"WHR request failed ({type(e).__name__})") from None
        if resp.is_redirect:
            location = resp.headers.get("location", "")
            resp.close()
            url = urljoin(url, location)
            if not _on_site(url):
                raise RuntimeError("WHR redirect off site refused")
            continue
        if resp.status_code != 200:
            resp.close()
            raise RuntimeError(f"WHR download failed (HTTP {resp.status_code})")
        return resp
    raise RuntimeError("WHR download failed (too many redirects)")


def _get_text(client: httpx.Client, url: str) -> str:
    resp = _send(client, url)
    buf = bytearray()
    try:
        for chunk in resp.iter_bytes(1 << 16):
            buf += chunk
            if len(buf) > MAX_PAGE:
                raise RuntimeError(f"WHR data page is larger than {MAX_PAGE // 2**20} MB")
        return buf.decode(resp.encoding or "utf-8", errors="replace")
    except httpx.HTTPError as e:
        raise RuntimeError(f"WHR request failed ({type(e).__name__})") from None
    finally:
        resp.close()


def _stream(client: httpx.Client, url: str, dest: Path) -> None:
    resp = _send(client, url)
    size = 0
    try:
        with open(dest, "wb") as f:
            for chunk in resp.iter_bytes(1 << 20):
                size += len(chunk)
                if size > MAX_FILE:
                    raise RuntimeError(f"WHR download is larger than {MAX_FILE // 2**20} MB")
                f.write(chunk)
    except httpx.HTTPError as e:
        raise RuntimeError(f"WHR request failed ({type(e).__name__})") from None
    finally:
        resp.close()


def _sheet_rows(data: bytes) -> list[tuple]:
    if not data.startswith(b"PK\x03\x04"):
        head = data[:512].lstrip().lower()
        if head.startswith(b"<") or b"<html" in head:
            raise ValueError("WHR figure data is an HTML page, not an Excel workbook")
        raise ValueError("WHR figure data is not an xlsx workbook")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - any unreadable file is the same problem
        raise ValueError("WHR figure data is not an xlsx workbook") from None
    try:
        sheet = next((ws for ws in wb.worksheets if ws.title.startswith(SHEET_PREFIX)), None)
        if sheet is None:
            raise ValueError(f"WHR workbook has no '{SHEET_PREFIX}' sheet")
        return list(sheet.iter_rows(values_only=True))
    finally:
        wb.close()


def _norm(h) -> str:
    return " ".join(str(h).split()) if h is not None else ""


def _year(v, n: int) -> str:
    if isinstance(v, bool):
        v = None
    if isinstance(v, (int, float)) and float(v).is_integer() and 1900 < v < 2200:
        return str(int(v))
    if isinstance(v, str) and re.fullmatch(r"\d{4}", v.strip()):
        return v.strip()
    raise ValueError(f"WHR figure data row {n}: the Year cell is not a year")


def _vintage(file: str) -> str | None:
    m = _EDITION.match(file)
    if m:
        return f"WHR{m.group(1)} (Figure 2.1 data)"
    return file or None
