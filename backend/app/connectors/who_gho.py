"""WHO Global Health Observatory (GHO) OData API connector: a curated list of indicator codes.

Verified 2026-12-02 (live calls, no key):
- Endpoint: https://ghoapi.azureedge.net/api/ (documented at
  who.int/data/gho/info/gho-odata-api). ``GET /api/<IndicatorCode>`` returns
  ``{"@odata.context", "value": [...]}``; ``GET /api/Indicator`` lists the 3095 codes with
  their names. No key, no login. Data is current: WHOSIS_000001 rows carry Date 2026-10-01.
- Status: WHO's legacy page (who.int/data/gho/legacy) says this API "will be deprecated near
  the end of 2025" in favour of a "World Health Data Hub OData API" with standardised field
  names, but that link still points nowhere and the old API keeps serving updated data. When
  it goes, the run fails with a clear error (404 for every code, or HTML instead of JSON)
  and nothing is removed; the connector will then need the new endpoint.
- Rows: IndicatorCode, SpatialDimType (COUNTRY, REGION, WORLDBANKINCOMEGROUP, GLOBAL,
  UNSDGREGION, ...), SpatialDim (ISO3 for countries), TimeDimType (YEAR for every default),
  TimeDim, Dim1..Dim3 with their types (SEX, AGEGROUP, WEALTHQUINTILE, RESIDENCEAREATYPE, ...),
  DataSourceDim, Value (display text such as "48.1 [45.4-50.8]"), NumericValue, Date (last
  update). ``$select`` trims the answer to the fields used (about 60% smaller).
- Paging: ``$top`` is capped at 1000 (HTTP 400 above it), but a request without ``$top``
  returns the whole indicator in one answer (MDG_0000000007: 64,510 rows, about 28 MB, about
  a minute) with no ``@odata.nextLink``. ``$count=true`` adds ``@odata.count``. The connector
  follows ``@odata.nextLink`` if the server ever pages (only to this host), and fails the run
  when the rows received fall short of ``@odata.count`` or a later page fails.
- Unknown code: HTTP 404 with an empty body (a per-series failure).
- A live run on 2026-12-02 got HTTP 504 (gateway timeout from the azureedge CDN) for one
  indicator; a re-fetch of all 32 a few minutes later answered 200 for each. So a 5xx, 429
  or transport error on a series is retried once after a pause, then fails only that series
  (the run is incomplete, not failed). A failure on a later page still fails the run. Each answer is streamed
  to disk before it is read.
- Terms (WHO data policy, who.int/about/policies/publishing/data-policy/terms-and-conditions,
  read 2026-12-02): a royalty-free, worldwide, non-exclusive right to use, reproduce, extract
  and distribute WHO datasets for public health purposes; copyright stays with WHO. Credit
  WHO, the dataset title, the year and the date of access. No resale, no use to promote a
  commercial enterprise, no suggestion of WHO endorsement, no alteration beyond minimal
  style changes without permission. Nothing addresses or forbids automated access; the
  OData API exists for it. No published rate limit; requests are sequential.
- DEFAULT_SERIES: 32 codes, each checked live to exist and hold data up to 2021-2025
  (2026-12-02): life expectancy and HALE, UHC service coverage index, child and maternal
  mortality, adolescent births, skilled birth attendance, DTP3 and measles immunisation,
  TB, HIV, malaria, NCD mortality, obesity, tobacco, alcohol, suicide, road traffic deaths,
  homicide, PM2.5, safe water and sanitation, stunting, doctors and nurses, health spending
  (% GDP, per capita, out-of-pocket share) and catastrophic health spending.

Rows: dataset and indicator are the code. Country is SpatialDim (ISO3 for countries; WHO's
own codes for aggregates, which also get a ``spatial_type`` dim). Each non-empty DimN becomes
a dim named after its type in lower case, with the type prefix dropped from the value
(SEX_FMLE -> sex=FMLE). Period is the year. Value is NumericValue, else the Value text.
"""

from __future__ import annotations

import gzip
import json
import os
import time
from pathlib import Path
from urllib.parse import quote

import httpx

from app.connectors import curated
from app.connectors.base import IndicatorMeta, ParseResult
from app.core.canonical import RawRow

API = "https://ghoapi.azureedge.net/api"
HEADERS = {"User-Agent": "KPI-Monitor/1.0", "Accept": "application/json"}
FORMAT = "kpi-who-gho-1"
FIELDS = ("SpatialDimType", "SpatialDim", "TimeDimType", "TimeDim", "TimeDimensionValue",
          "Dim1Type", "Dim1", "Dim2Type", "Dim2", "Dim3Type", "Dim3",
          "DataSourceDimType", "DataSourceDim", "NumericValue", "Value", "Date")
SELECT = ",".join(("IndicatorCode", *FIELDS))
TIMEOUT = httpx.Timeout(60, read=300)  # big indicators take about a minute
MAX_PAGES = 500


class WhoGho:
    slug = "who-gho"
    name = "WHO Global Health Observatory"
    area = "social"
    access = "api"
    raw_suffix = ".json.gz"
    attribution = "Source: World Health Organization (WHO), Global Health Observatory"
    RETRY_PAUSE = 5.0  # seconds before the one retry of a series after a 5xx, 429 or timeout
    DEFAULT_SERIES: tuple[str, ...] = (
        "WHOSIS_000001",  # life expectancy at birth
        "WHOSIS_000002",  # healthy life expectancy (HALE) at birth
        "WHOSIS_000015",  # life expectancy at 60
        "UHC_INDEX_REPORTED",  # UHC service coverage index (SDG 3.8.1)
        "MDG_0000000001",  # infant mortality rate
        "MDG_0000000007",  # under-five mortality rate
        "WHOSIS_000003",  # neonatal mortality rate
        "MDG_0000000026",  # maternal mortality ratio
        "MDG_0000000003",  # adolescent birth rate
        "MDG_0000000025",  # births attended by skilled personnel
        "WHS4_100",  # DTP3 immunisation coverage
        "WHS8_110",  # measles (MCV1) immunisation coverage
        "MDG_0000000020",  # tuberculosis incidence
        "HIV_0000000026",  # new HIV infections
        "MALARIA_EST_INCIDENCE",  # malaria incidence
        "NCDMORT3070",  # probability of dying 30-70 from the four main NCDs
        "NCD_BMI_30A",  # adult obesity (age-standardised)
        "M_Est_tob_curr_std",  # current tobacco use (age-standardised)
        "SA_0000001688",  # alcohol consumption per capita
        "MH_12",  # suicide rate (age-standardised)
        "RS_198",  # road traffic death rate
        "VIOLENCE_HOMICIDERATE",  # homicide rate
        "SDGPM25",  # PM2.5 concentration
        "WSH_WATER_SAFELY_MANAGED",  # safely managed drinking water
        "WSH_SANITATION_SAFELY_MANAGED",  # safely managed sanitation
        "NUTSTUNTINGPREV",  # stunting among children under 5
        "HWF_0001",  # medical doctors per 10,000
        "HWF_0006",  # nurses and midwives per 10,000
        "GHED_CHEGDP_SHA2011",  # current health expenditure, % of GDP
        "GHED_CHE_pc_US_SHA2011",  # current health expenditure per capita, US$
        "GHED_OOPSCHE_SHA2011",  # out-of-pocket share of health expenditure
        "FINPROTECTION_CATA_TOT_10_POP",  # catastrophic health spending (>10% of budget)
    )

    # --- download ------------------------------------------------------------------------

    def download(self, client: httpx.Client, dest: Path, series: list[str]) -> None:
        names = self._names(client)
        part = dest.with_name(dest.name + ".part")
        tmp = dest.with_name(dest.name + ".page")
        try:
            with gzip.open(part, "wt", encoding="utf-8") as out:
                out.write(json.dumps({"format": FORMAT, "series": list(series),
                                      "fields": list(FIELDS)}) + "\n")
                for sid in series:
                    rows, reason = self._series(client, sid, tmp)
                    entry = ({"series": sid, "failed": reason} if reason is not None
                             else {"series": sid, "rows": rows})
                    out.write(json.dumps(entry) + "\n")
                out.write(json.dumps({"end": True, "names": {s: names[s] for s in series
                                                              if s in names}}) + "\n")
            os.replace(part, dest)
        finally:
            for p in (part, tmp):
                p.unlink(missing_ok=True)

    def _names(self, client: httpx.Client) -> dict[str, str]:
        """Indicator names from /api/Indicator; on any problem the codes stand in."""
        try:
            resp = client.get(f"{API}/Indicator", headers=HEADERS, timeout=TIMEOUT)
            body = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return {}
        items = body.get("value") if isinstance(body, dict) else None
        out: dict[str, str] = {}
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and item.get("IndicatorCode") and item.get("IndicatorName"):
                out[str(item["IndicatorCode"])] = str(item["IndicatorName"]).strip()
        return out

    def _page(self, client: httpx.Client, url: str, params: dict | None,
              tmp: Path) -> tuple[dict | None, str | None, bool]:
        """One answer streamed to `tmp`: (body, None, False), or (None, reason, retryable) for
        an HTTP error or a transport failure. Raises when the answer is not OData JSON. No
        URL or exception text gets out."""
        try:
            with client.stream("GET", url, params=params, headers=HEADERS,
                               timeout=TIMEOUT) as resp:
                status = resp.status_code
                if status == 404:
                    return None, "unknown id", False
                if status != 200:
                    return None, f"HTTP {status}", status == 429 or status >= 500
                with open(tmp, "wb") as f:
                    for chunk in resp.iter_bytes():
                        f.write(chunk)
        except httpx.HTTPError as e:
            return None, type(e).__name__, True
        try:
            with open(tmp, encoding="utf-8") as f:
                body = json.load(f)
        except (ValueError, UnicodeDecodeError):
            body = None
        if not isinstance(body, dict):
            raise ValueError("WHO GHO answered HTTP 200 with something that is not JSON")
        if not isinstance(body.get("value"), list):
            raise ValueError("WHO GHO answer lacks the OData value list")
        return body, None, False

    def _series(self, client: httpx.Client, sid: str, tmp: Path) -> tuple[list | None, str | None]:
        url: str = f"{API}/{quote(sid, safe='')}"
        params: dict | None = {"$count": "true", "$select": SELECT}
        rows: list[list] = []
        count = None
        for page_no in range(MAX_PAGES):
            body, reason, retryable = self._page(client, url, params, tmp)
            if retryable and page_no == 0:  # one retry: the CDN sometimes answers 504
                if self.RETRY_PAUSE:
                    time.sleep(self.RETRY_PAUSE)
                body, reason, retryable = self._page(client, url, params, tmp)
            if reason is not None:
                if page_no:  # a later page failing fails the run, never a partial series
                    raise RuntimeError(f"WHO GHO paging failed ({reason})")
                # only this series fails (an unknown code, or the CDN's 504 twice); the
                # run fails when every series does
                return None, reason
            if page_no == 0:
                count = body.get("@odata.count")
                if not isinstance(count, int):
                    raise ValueError("WHO GHO answer lacks @odata.count")
            for item in body["value"]:
                if not isinstance(item, dict):
                    raise ValueError("WHO GHO row is not an object")
                rows.append([item.get(k) for k in FIELDS])
            nxt = body.get("@odata.nextLink")
            if not nxt:
                break
            if not (isinstance(nxt, str) and nxt.startswith(API + "/")):
                raise ValueError("WHO GHO next page link is not on the GHO API host")
            url, params = nxt, None
        else:
            raise ValueError(f"WHO GHO kept paging past {MAX_PAGES} pages")
        if len(rows) != count:
            raise ValueError(f"WHO GHO returned {len(rows)} of {count} rows for one series")
        return rows, None

    # --- parse ---------------------------------------------------------------------------

    @staticmethod
    def _read(raw: Path) -> tuple[dict, list[dict], dict]:
        try:
            with gzip.open(raw, "rt", encoding="utf-8") as f:
                lines = [json.loads(line) for line in f if line.strip()]
        except (OSError, EOFError, ValueError, UnicodeDecodeError):
            raise ValueError("not a WHO GHO raw file (not gzipped JSON lines)") from None
        if not lines or not isinstance(lines[0], dict) or lines[0].get("format") != FORMAT \
                or not isinstance(lines[0].get("series"), list) \
                or lines[0].get("fields") != list(FIELDS):
            raise ValueError("not a WHO GHO raw file (missing or unknown header)")
        end = lines[-1]
        if len(lines) < 2 or not isinstance(end, dict) or end.get("end") is not True:
            raise ValueError("WHO GHO raw file is truncated (no end line)")
        return lines[0], lines[1:-1], end

    def parse(self, raw: Path) -> ParseResult:
        header, entries, end = self._read(Path(raw))
        series = [str(s) for s in header["series"]]
        names = end.get("names") if isinstance(end.get("names"), dict) else {}
        by_sid = {e.get("series"): e for e in entries if isinstance(e, dict)}
        failed: dict[str, str] = {}
        rows: list[RawRow] = []
        metas: list[IndicatorMeta] = []
        dates: list[str] = []
        for sid in series:
            entry = by_sid.get(sid)
            if entry is None:
                failed[sid] = "missing from raw file"
                continue
            if "failed" in entry:
                failed[sid] = str(entry["failed"])
                continue
            got = [r for r in (self._row(sid, v) for v in entry.get("rows") or []) if r]
            if not got:
                failed[sid] = "no rows"
                continue
            rows.extend(got)
            metas.append(IndicatorMeta(code=sid, name=str(names.get(sid) or sid)))
            dates.extend(str(v[15])[:10] for v in entry["rows"] if v[15])
        result = ParseResult(rows=rows, complete=True, indicators=metas,
                             vintage=f"WHO GHO (latest update {max(dates)})" if dates else None)
        return curated.apply_series_failures(result, failed, series)

    @staticmethod
    def _row(sid: str, v: list) -> RawRow | None:
        if not isinstance(v, list) or len(v) != len(FIELDS):
            raise ValueError("WHO GHO raw row has the wrong shape")
        rec = dict(zip(FIELDS, v))
        value = rec["NumericValue"]
        if value is None:
            value = (rec["Value"] or "").strip() or None
        if value is None:
            return None
        dims: dict[str, str] = {}
        for t, d in (("Dim1Type", "Dim1"), ("Dim2Type", "Dim2"), ("Dim3Type", "Dim3"),
                     ("DataSourceDimType", "DataSourceDim")):
            typ, val = rec[t], rec[d]
            if typ and val is not None:
                val = str(val)
                prefix = f"{typ}_"
                dims[str(typ).lower()] = val[len(prefix):] if val.startswith(prefix) else val
        spatial_type = rec["SpatialDimType"]
        if spatial_type and spatial_type != "COUNTRY":
            dims["spatial_type"] = str(spatial_type)
        time = rec["TimeDim"]
        if rec["TimeDimType"] == "YEAR" and isinstance(time, (int, float)):
            period = str(int(time))
        else:
            period = str(rec["TimeDimensionValue"] or (time if time is not None else ""))
        return RawRow(dataset=sid, indicator=sid, country=str(rec["SpatialDim"] or ""),
                      period=period, value=value, dims=dims)
