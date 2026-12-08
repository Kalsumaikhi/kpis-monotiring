"""UNDP Human Development Reports (HDR): composite indices time series and the global MPI.

Verified 2026-11-28 on hdr.undp.org:
- The downloads page https://hdr.undp.org/data-center/documentation-and-downloads links the
  public files. Their names carry the report edition, so the connector reads the links from
  that page each run (only https links on hdr.undp.org are followed):
  - "All composite indices and components time series":
    /sites/default/files/2025_HDR/HDR25_Composite_indices_complete_time_series.csv on
    2026-11-28 (about 2 MB, 1990-2023); by 2026-12-02 the page linked
    /sites/default/files/2026_HDR/HDR26_Composite_indices_complete_time_series.csv
    (2.2 MB, Last-Modified 2026-11-27, 1990-2025, same layout). No key, no sign-in.
  - "Multidimensional Poverty Index 2026 statistical data tables 1 and 2":
    /sites/default/files/publications/additional-files/2026-10/2026_gMPI_Table1and2.xlsx
    (about 130 KB, Last-Modified 2026-10-10).
- The HDRO DataPRISM API (prism.hdrdata.org) needs a registered key (X-API-Key header); the
  public files above cover HDI, GDI, GII and MPI, so no key is used.
- Terms (hdr.undp.org/terms-use): Creative Commons Attribution 3.0 IGO; credit UNDP, link
  the licence, use the latest data. robots.txt disallows only admin/search paths.
- Update cadence: the composite file once a year with the Human Development Report; the MPI
  tables once a year (October).
- Composite CSV: cp1252 (e.g. "Côte d'Ivoire" is byte F4), CRLF. Columns iso3, country,
  hdicode, region, then <indicator>_<year> (hdi_1990 ... hdi_2023, hdi_rank_2023, ...). One
  row per country, then aggregates with codes like ZZA.VHHD and last ZZK.WORLD (kept as-is).
  Indicator codes and names come from HDR25_Composite_indices_metadata.xlsx (codebook).
- MPI workbook, sheet 1 (Table 1, current estimates): a formatted report table. The row with
  "Country" in column A ends a five-row header; country rows have the name in column A and
  "<year or years> <survey letter>" (e.g. "2022/2023 M") in column B; values sit in fixed
  columns with footnote letters in the columns between; ".." means no value. Aggregates have
  no survey year and are skipped. Country names match the composite file's except "Naoero"
  (Nauru). Table 2 (harmonised trends) is not read.

Rows: dataset "HDR" (composite, period = year) and "HDR-MPI" (period = survey years, e.g.
"2022/2023"; indicators prefixed mpi_). Country is ISO3 (from the composite file for MPI).
The single-year rank and group columns (hdi_rank, gdi_group, gii_rank, rankdiff_hdi_phdi:
only the edition's last year is published) are stored under the fixed period "latest", with
the data year in the indicator description, so a new edition alters them instead of
removing about 700 rows and adding them again under the new year.
If the MPI table is missing, answers 404 or its layout changed, the run is incomplete (MPI
rows are kept, nothing removed) and the composite data still goes in.

Download: links are read from every href on the downloads page (HTML-unescaped, either quote
type); of several matching links the latest edition wins (highest numbers in the file name).
Redirects are followed by hand and every hop must stay https on hdr.undp.org.
Each file is capped at MAX_FILE (100 MB) and the page at MAX_PAGE (5 MB); more fails the run.
vintage = the composite edition from its file name ("HDR26 composite indices"); each edition
restates the back series, so baseline_on_new_vintage stores the first run of a new edition as
a silent baseline. The MPI table has its own edition ("gMPI 2026", from its file name),
tracked apart as ParseResult.part_vintages["mpi"]: a new MPI edition, or MPI rows after runs
without any, are stored silently for the MPI indicators only. A run with no MPI rows (404,
no link, changed layout) keeps the stored MPI edition and rows. The incomplete warnings start
with "incomplete: " (the Incomplete badge and the Mattermost note read it).
"""

from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import zipfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

import httpx
import openpyxl

from app.connectors.base import IndicatorMeta, ParseResult
from app.core.canonical import RawRow

DOWNLOADS_URL = "https://hdr.undp.org/data-center/documentation-and-downloads"
HEADERS = {"User-Agent": "KPI-Monitor/1.0"}
HOST = "hdr.undp.org"
_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
_COMPOSITE_LINK = re.compile(r"_Composite_indices_complete_time_series\.csv$")
_MPI_LINK = re.compile(r"gMPI_Table1and2\.xlsx$")
MAX_REDIRECTS = 5
MAX_FILE = 100 << 20  # bytes per downloaded file (the composite CSV is about 2 MB)
MAX_PAGE = 5 << 20  # the downloads page is well under 100 KB
# Single-year rank and group columns (hdi_rank_2023, gdi_group_2023, ...): the year moves on
# with each edition, so they are stored under this fixed period instead.
LATEST = "latest"
_RANK_OR_GROUP = re.compile(r"rank|group")
ID_COLS = ("iso3", "country")
WORLD = "ZZK.WORLD"
_YEAR_COL = re.compile(r"^(.+)_(\d{4})$")
_SURVEY = re.compile(r"^(\d{4}(?:/\d{4})?) [A-Z]")
MPI_ALIASES = {"Naoero": "NRU"}
NO_MPI = "MPI rows kept as they are"
INCOMPLETE = "incomplete: "  # the prefix the Incomplete badge and the Mattermost note read

# HDR25_Composite_indices_metadata.xlsx, sheet "codebook" (short name -> full name)
CODEBOOK = {
    "hdi_rank": "HDI Rank",
    "hdi": "Human Development Index (value)",
    "le": "Life Expectancy at Birth (years)",
    "eys": "Expected Years of Schooling (years)",
    "mys": "Mean Years of Schooling (years)",
    "gnipc": "Gross National Income Per Capita (2021 PPP$)",
    "gdi_group": "GDI Group",
    "gdi": "Gender Development Index (value)",
    "hdi_f": "HDI female (value)",
    "le_f": "Life Expectancy at Birth, female (years)",
    "eys_f": "Expected Years of Schooling, female (years)",
    "mys_f": "Mean Years of Schooling, female (years)",
    "gni_pc_f": "Gross National Income Per Capita, female (2021 PPP$)",
    "hdi_m": "HDI male (value)",
    "le_m": "Life Expectancy at Birth, male (years)",
    "eys_m": "Expected Years of Schooling, male (years)",
    "mys_m": "Mean Years of Schooling, male (years)",
    "gni_pc_m": "Gross National Income Per Capita, male (2021 PPP$)",
    "ihdi": "Inequality-adjusted Human Development Index (value)",
    "coef_ineq": "Coefficient of human inequality",
    "loss": "Overall loss (%)",
    "ineq_le": "Inequality in life expectancy",
    "ineq_edu": "Inequality in education",
    "ineq_inc": "Inequality in income",
    "gii_rank": "GII Rank",
    "gii": "Gender Inequality Index (value)",
    "mmr": "Maternal Mortality Ratio (deaths per 100,000 live births)",
    "abr": "Adolescent Birth Rate (births per 1,000 women ages 15-19)",
    "se_f": "Population with at least some secondary education, female (% ages 25 and older)",
    "se_m": "Population with at least some secondary education, male (% ages 25 and older)",
    "pr_f": "Share of seats in parliament, female (% held by women)",
    "pr_m": "Share of seats in parliament, male (% held by men)",
    "lfpr_f": "Labour force participation rate, female (% ages 15 and older)",
    "lfpr_m": "Labour force participation rate, male (% ages 15 and older)",
    "rankdiff_hdi_phdi": "PHDI: difference from HDI rank",
    "phdi": "Planetary pressures-adjusted Human Development Index (value)",
    "diff_hdi_phdi": "PHDI: difference from HDI value (%)",
    "co2_prod": "Carbon dioxide emissions per capita (production) (tonnes)",
    "mf": "Material footprint per capita (tonnes)",
    "pop_total": "Population, total (millions)",
}

# MPI Table 1: 0-based column -> (code, name, unit, header text that must be in that column)
MPI_COLUMNS = {
    3: ("mpi_value", "Multidimensional Poverty Index (value)", None, "Value"),
    5: ("mpi_headcount", "MPI: population in multidimensional poverty, headcount (%)", "%",
        "Headcount"),
    11: ("mpi_intensity", "MPI: intensity of deprivation (%)", "%", "Intensity of deprivation"),
    13: ("mpi_inequality", "MPI: inequality among the poor (value)", None,
         "Inequality among the poor"),
    15: ("mpi_severe", "MPI: population in severe multidimensional poverty (%)", "%",
         "severe multidimensional poverty"),
    17: ("mpi_vulnerable", "MPI: population vulnerable to multidimensional poverty (%)", "%",
         "vulnerable to multidimensional poverty"),
    19: ("mpi_contrib_health", "MPI: contribution of health deprivation (%)", "%", "Health"),
    21: ("mpi_contrib_education", "MPI: contribution of education deprivation (%)", "%",
         "Education"),
    23: ("mpi_contrib_living", "MPI: contribution of standard of living deprivation (%)", "%",
         "Standard of living"),
}
MPI_SURVEY_COL = (1, "Year and survey")
MPI_TITLE = (1, "Multidimensional Poverty Index")


class _MpiProblem(Exception):
    """The MPI table can't be used; str(e) is the warning."""


class _NotFound(RuntimeError):
    """HTTP 404 for a file the downloads page links to."""


def _on_site(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname == HOST


def _send(client: httpx.Client, url: str) -> httpx.Response:
    """GET with redirects followed by hand, so every hop is re-checked: https on
    hdr.undp.org only. Returns an open streaming response with status 200 (the caller
    closes it); raises _NotFound for 404 and RuntimeError otherwise, with no URL in it."""
    for _ in range(MAX_REDIRECTS + 1):
        try:
            resp = client.send(client.build_request("GET", url, headers=HEADERS),
                               stream=True, follow_redirects=False)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise RuntimeError(f"HDR request failed ({type(e).__name__})") from None
        if resp.is_redirect:
            location = resp.headers.get("location", "")
            resp.close()
            url = urljoin(url, location)
            if not _on_site(url):
                raise RuntimeError("HDR redirect off site refused")
            continue
        if resp.status_code != 200:
            resp.close()
            cls = _NotFound if resp.status_code == 404 else RuntimeError
            raise cls(f"HDR download failed (HTTP {resp.status_code})")
        return resp
    raise RuntimeError("HDR download failed (too many redirects)")


class UndpHdr:
    slug = "undp-hdr"
    default_cron = "47 4 * * 6"  # weekly (Sat): the files change about twice a year
    name = "UNDP Human Development Reports"
    area = "social"
    access = "url"
    raw_suffix = ".zip"
    # Each edition recalculates the whole back series: the first run that finds a new edition
    # (vintage, from the file names) is stored as a silent baseline (pipeline hook).
    baseline_on_new_vintage = True
    attribution = ("Source: UNDP Human Development Report Office, Human Development Reports "
                   "data (CC BY 3.0 IGO)")

    # --- download ------------------------------------------------------------------------

    def download(self, client: httpx.Client, dest: Path) -> None:
        page = self._get_text(client, DOWNLOADS_URL)
        composite = self._link(page, _COMPOSITE_LINK)
        if composite is None:
            raise ValueError("the HDR downloads page has no link to the composite indices CSV")
        mpi = self._link(page, _MPI_LINK)
        part = dest.with_name(dest.name + ".part")
        tmp = dest.with_name(dest.name + ".member")
        try:
            with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
                self._stream(client, composite, tmp)
                z.write(tmp, "composite.csv")
                mpi_error = None
                if mpi is not None:
                    try:
                        self._stream(client, mpi, tmp)
                    except _NotFound:
                        mpi_error = "HTTP 404"  # the run is incomplete, MPI rows are kept
                    else:
                        z.write(tmp, "mpi.xlsx")
                sources = {"composite": PurePosixPath(urlsplit(composite).path).name,
                           "mpi": PurePosixPath(urlsplit(mpi).path).name if mpi else None}
                if mpi_error:
                    sources["mpi_error"] = mpi_error
                z.writestr("sources.json", json.dumps(sources))
            os.replace(part, dest)
        finally:
            tmp.unlink(missing_ok=True)
            part.unlink(missing_ok=True)

    @staticmethod
    def _link(page: str, pattern: re.Pattern) -> str | None:
        """The https link on hdr.undp.org whose file name matches, of the latest edition
        (the highest numbers in the file name: HDR26 over HDR25, 2026_gMPI over 2025_gMPI);
        on a tie the first on the page. Hrefs are HTML-unescaped, in either quote type."""
        best: tuple[tuple[int, ...], str] | None = None
        for href in _HREF.findall(page):
            url = urljoin(DOWNLOADS_URL, html.unescape(href).strip())
            if not _on_site(url):
                continue
            name = PurePosixPath(urlsplit(url).path).name
            if not pattern.search(name):
                continue
            key = tuple(int(n) for n in re.findall(r"\d+", name))
            if best is None or key > best[0]:
                best = (key, url)
        return best[1] if best else None

    @staticmethod
    def _get_text(client: httpx.Client, url: str) -> str:
        resp = _send(client, url)
        buf = bytearray()
        try:
            for chunk in resp.iter_bytes(1 << 16):
                buf += chunk
                if len(buf) > MAX_PAGE:
                    raise RuntimeError(f"HDR downloads page is larger than {MAX_PAGE // 2**20} MB")
            return buf.decode(resp.encoding or "utf-8", errors="replace")
        except httpx.HTTPError as e:
            raise RuntimeError(f"HDR request failed ({type(e).__name__})") from None
        finally:
            resp.close()

    @staticmethod
    def _stream(client: httpx.Client, url: str, dest: Path) -> None:
        resp = _send(client, url)
        size = 0
        try:
            with open(dest, "wb") as f:
                for chunk in resp.iter_bytes(1 << 20):
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise RuntimeError(f"HDR download is larger than {MAX_FILE // 2**20} MB")
                    f.write(chunk)
        except httpx.HTTPError as e:
            raise RuntimeError(f"HDR request failed ({type(e).__name__})") from None
        finally:
            resp.close()

    # --- parse ---------------------------------------------------------------------------

    def parse(self, raw: Path) -> ParseResult:
        with zipfile.ZipFile(raw) as z:
            names = set(z.namelist())
            for n in ("composite.csv", "sources.json"):
                if n not in names:
                    raise ValueError(f"HDR raw zip lacks {n}")
            sources = json.loads(z.read("sources.json"))
            text = _decode(z.read("composite.csv"))
            mpi_bytes = z.read("mpi.xlsx") if "mpi.xlsx" in names else None
        header, codes, latest = _check_composite(text)
        iso_by_name = {r["country"].strip(): r["iso3"].strip()
                       for r in csv.DictReader(io.StringIO(text)) if r.get("iso3")}

        warnings: list[str] = []
        complete = True
        mpi_rows: list[RawRow] = []
        if sources.get("mpi_error"):
            complete = False
            warnings.append(f"{INCOMPLETE}MPI table download failed ({sources['mpi_error']}), "
                            f"{NO_MPI}")
        elif mpi_bytes is None or not sources.get("mpi"):
            complete = False
            warnings.append(f"{INCOMPLETE}MPI table not found on the HDR downloads page, {NO_MPI}")
        else:
            try:
                mpi_rows, unmatched = _mpi_rows(mpi_bytes, iso_by_name)
            except _MpiProblem as e:
                complete = False
                warnings.append(f"{INCOMPLETE}{e}, {NO_MPI}")
            else:
                if unmatched:
                    warnings.append("MPI countries without an ISO3 code in the HDR file: "
                                    + ", ".join(sorted(unmatched)))

        warnings.sort(key=lambda w: not w.startswith(INCOMPLETE))  # the incomplete note first
        indicators = [IndicatorMeta(
            code=c, name=CODEBOOK.get(c, c),
            description=(f"Latest edition only (stored under period \"{LATEST}\"); "
                         f"data year {latest[c]}") if c in latest else None)
            for c in codes]
        parts: dict[str, tuple[str, list[str]]] = {}
        if mpi_rows:
            indicators += [IndicatorMeta(code=code, name=name, unit=unit)
                           for code, name, unit, _ in MPI_COLUMNS.values()]
            # The MPI table has its own edition (October): tracked apart from the composite
            # release, so a new MPI edition or the first MPI rows after a run without them
            # are stored silently, MPI only (pipeline, part_vintages).
            parts["mpi"] = (_mpi_edition(sources),
                            [code for code, _, _, _ in MPI_COLUMNS.values()])
        return ParseResult(
            rows=_chain(_composite_rows(text, header, latest), mpi_rows),
            complete=complete,
            indicators=indicators,
            vintage=_vintage(sources),
            warnings=warnings,
            part_vintages=parts,
        )


def _decode(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    if text.lstrip()[:1] == "<":
        raise ValueError("HDR composite file is HTML, not CSV")
    return text


def _check_composite(text: str) -> tuple[list[str], list[str], dict[str, str]]:
    """(header, indicator codes, {single-year rank or group code: its year})."""
    reader = csv.reader(io.StringIO(text))
    header = [h.strip() for h in next(reader, [])]
    missing = [c for c in ID_COLS if c not in header]
    if missing:
        raise ValueError(f"HDR composite CSV lacks columns: {missing}")
    years: dict[str, list[str]] = {}
    for h in header:
        if m := _YEAR_COL.match(h):
            years.setdefault(m.group(1), []).append(m.group(2))
    codes = list(years)
    latest = {c: y[0] for c, y in years.items() if len(y) == 1 and _RANK_OR_GROUP.search(c)}
    if not codes:
        raise ValueError("HDR composite CSV has no year columns")
    iso = header.index("iso3")
    if not any(row and row[iso].strip() == WORLD for row in reader):
        raise ValueError(f"HDR composite CSV has no World row ({WORLD}); truncated file?")
    return header, codes, latest


def _composite_rows(text: str, header: list[str], latest: dict[str, str]) -> Iterator[RawRow]:
    iso = header.index("iso3")
    cols = [(i, m.group(1), LATEST if m.group(1) in latest else m.group(2))
            for i, h in enumerate(header) if (m := _YEAR_COL.match(h))]
    for row in csv.reader(io.StringIO(text)):
        if not row or row[iso].strip() in ("", "iso3"):
            continue
        country = row[iso].strip()
        for i, code, year in cols:
            value = row[i].strip() if i < len(row) else ""
            if value:
                yield RawRow(dataset="HDR", indicator=code, country=country, period=year,
                             value=value)


def _mpi_rows(data: bytes, iso_by_name: dict[str, str]) -> tuple[list[RawRow], set[str]]:
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - any unreadable file is the same problem
        raise _MpiProblem("MPI table could not be read (not an xlsx workbook)") from None
    try:
        rows = list(wb.worksheets[0].iter_rows(values_only=True))
    finally:
        wb.close()
    start = next((i for i, r in enumerate(rows) if r and r[0] == "Country"), None)
    if start is None or start < 4:
        raise _MpiProblem("MPI table layout changed (no Country header row)")

    def head(col: int) -> str:
        return " ".join(str(r[col]) for r in rows[start - 4:start + 1]
                        if col < len(r) and r[col] is not None)

    checks = [MPI_SURVEY_COL, MPI_TITLE] + [(c, spec[3]) for c, spec in MPI_COLUMNS.items()]
    bad = [f"column {c + 1}" for c, want in checks if want not in head(c)]
    if bad:
        raise _MpiProblem(f"MPI table layout changed ({', '.join(bad)})")

    out: list[RawRow] = []
    unmatched: set[str] = set()
    for r in rows[start + 1:]:
        if not r or not isinstance(r[0], str) or not isinstance(r[1], str):
            continue
        m = _SURVEY.match(r[1].strip())
        if not m:
            continue
        name = r[0].strip()
        country = MPI_ALIASES.get(name) or iso_by_name.get(name)
        if country is None:
            unmatched.add(name)
            country = name
        for col, (code, _, _, _) in MPI_COLUMNS.items():
            v = r[col] if col < len(r) else None
            if v is None or (isinstance(v, str) and v.strip() in ("", "..")):
                continue
            out.append(RawRow(dataset="HDR-MPI", indicator=code, country=country,
                              period=m.group(1), value=v))
    if not out:
        raise _MpiProblem("MPI table has no country rows")
    return out, unmatched


def _chain(first: Iterator[RawRow], second: list[RawRow]) -> Iterator[RawRow]:
    yield from first
    yield from second


def _vintage(sources: dict) -> str | None:
    """The composite edition only, e.g. "HDR26 composite indices" (never contains "; ", the
    run-error marker separator); the MPI edition is tracked apart (part_vintages)."""
    comp = str(sources.get("composite") or "")
    return f"{comp.split('_', 1)[0]} composite indices" if comp else None


def _mpi_edition(sources: dict) -> str:
    mpi = str(sources.get("mpi") or "")
    return f"gMPI {mpi.split('_', 1)[0]}" if mpi else "gMPI"
