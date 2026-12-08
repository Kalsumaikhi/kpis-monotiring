"""UNESCO Institute for Statistics (UIS) Data API connector: a curated list of indicators.

Verified 2026-12-02 (live calls, no key; OpenAPI spec at
https://api.uis.unesco.org/api/public/openapi/schema.json, docs at
https://api.uis.unesco.org/api/public/documentation/):
- The old UIS SDMX API reached end of life in June 2020. Its replacement is this UIS Data API
  (v1.0.0 2024-09-11, latest change 1.0.3 on 2026-09-14). The API root answers 404; the
  endpoints live under /api/public/. A Bulk Data Download Service (databrowser.uis.unesco.org/
  resources/bulk) offers whole datasets as flat files; per-indicator API calls are much
  smaller for a curated list, so the API is used.
- ``GET /api/public/versions/default`` returns the current data version
  (``{"version": "20261125-0771d5ca", "publicationDate": ..., "themeDataStatus": [...]}``).
  Each run reads it first and pins every data request to it, so one run never mixes two
  releases (and the URLs stay cacheable, as the docs advise).
- ``GET /api/public/data/indicators?indicator=<id>&geoUnitType=NATIONAL&indicatorMetadata=true
  &version=<v>`` returns ``{"hints": [...], "records": [{"indicatorId", "geoUnit", "year",
  "value", "magnitude", "qualifier"}], "indicatorMetadata": [{"indicatorCode", "name", ...}]}``.
  Parameters are sent in the order the docs list them. geoUnit is ISO3 for NATIONAL.
  Regional ids are long names that carry an edition date ("GPE: Low income WB FY27, August
  2026"), so aggregates are not fetched: each edition would read as removals and additions.
- Unknown id: HTTP 200 with ``records: []`` and the hint ``UIS::HINT::001 "The indicator could
  not be found, <id>"`` (a per-series failure). No paging: an answer holds at most 100,000
  records and a bigger query fails with HTTP 400 (a per-series failure; the defaults hold
  at most about 9,000 national records each). The ``Accept-Encoding`` header is required
  (httpx sends gzip by default).
- Magnitude NIL means a real 0; NA comes with value 0 but means not applicable, and SUPP and
  INCLUDED come with no value. Disaggregations (sex, level, ...) are part of the indicator id,
  so rows carry no dims. Qualifier (UIS_EST, NAT_EST) is a flag, not a key, and is not kept.
- A 5xx, 429 or transport error on one indicator is retried once after a pause, then fails
  only that series (the run is incomplete). Three such failures in a row fail the run as
  "UIS unreachable"; the run also fails when every series fails, or when the default
  version can't be read (also retried once). Redirects are never followed (a 3xx fails that
  series).
- Each UIS release (a new data version, a few times a year) revises past values across
  the board, so a run whose version differs from the last applied run's is stored as a
  silent baseline with the warning "new release <vintage>: values restated, stored as a
  baseline" (baseline_on_new_vintage, pipeline), not as thousands of "altered" alerts. The
  dashboard's attribution line names the version shown (attribution_needs_vintage).
- No rate limit ("There is currently no rate limiting in place"). No key.
- Licence: CC BY-SA 4.0 (API docs and databrowser.uis.unesco.org/terms-and-conditions, read
  2026-12-02). Credit: "Source: UNESCO Institute for Statistics (UIS), <URL>, <date of
  extraction>". No suggestion of UIS endorsement. Nothing restricts automated access.
- DEFAULT_SERIES: 31 ids, each checked live against version 20261125-0771d5ca (2026-12-02):
  education (completion, out-of-school, enrolment, literacy, learning proficiency, teachers,
  spending, attainment, student mobility), culture (cultural employment, heritage spending;
  the culture theme holds only about 30 small indicators) and R&D (GERD, researchers).

Catalogue search and check (Claude assistant; connectors/search.py), verified live
2026-12-08: ``GET /api/public/definitions/indicators`` (no version: the default one) lists
the 5556 indicators (about 2 MB, 80 KB gzipped) with ``indicatorCode``, ``name``, ``theme``,
``lastDataUpdate`` and ``dataAvailability.timeLine`` ``{min, max}`` (years). search filters
it locally (every query word in the name or code); check finds the code there and reports
``timeLine.max`` as the latest period, without fetching data (``fetched`` False).

Keys: two rows with the same key (dataset, indicator, country, period, dims) but different
values raise DuplicateKeyError in the pipeline (core/diff.py) and fail the run loudly; they
are never silently collapsed.

Rows: dataset and indicator are the UIS id, country is the ISO3 geoUnit (a record without one
is skipped and counted in a warning), period the year. A series with no name in the answer
sends no indicator metadata, so a stored name is kept.
Value is the number; with magnitude NA, SUPP or INCLUDED it is that word instead.
"""

from __future__ import annotations

import gzip
import json
import os
import time
from pathlib import Path

import httpx

from app.connectors import curated
from app.connectors import search as lookup
from app.connectors.base import IndicatorMeta, ParseResult
from app.core.canonical import RawRow

API = "https://api.uis.unesco.org/api/public"
HEADERS = {"User-Agent": "KPI-Monitor/1.0", "Accept": "application/json"}
FORMAT = "kpi-uis-1"
TIMEOUT = httpx.Timeout(60, read=180)
UNKNOWN_HINT = "UIS::HINT::001"
TEXT_MAGNITUDES = {"NA", "SUPP", "INCLUDED"}
UNREACHABLE_AFTER = 3  # retryable series failures in a row that fail the run


def _retryable(outcome: int | str) -> bool:
    """A transport failure (exception name), 429 or 5xx: worth one more try."""
    return isinstance(outcome, str) or outcome == 429 or outcome >= 500


class Uis:
    slug = "uis"
    default_cron = "53 5 * * 1"  # weekly (Mon): UIS publishes a few releases a year
    name = "UNESCO Institute for Statistics (UIS)"
    area = "cultural"
    access = "api"
    raw_suffix = ".json.gz"
    attribution = "Source: UNESCO Institute for Statistics (UIS), uis.unesco.org (CC BY-SA 4.0)"
    # Each UIS release (a new data version) restates past values across the board: it is
    # stored as a silent baseline, not thousands of "altered" alerts (pipeline, base.py).
    baseline_on_new_vintage = True
    attribution_needs_vintage = True  # the dashboard line names the data version shown
    RETRY_PAUSE = 5.0  # seconds before the one retry of a series after a 5xx, 429 or timeout
    DEFAULT_SERIES: tuple[str, ...] = (
        "CR.1", "CR.2", "CR.3",  # completion rate: primary, lower and upper secondary
        "ROFST.1.CP", "ROFST.2.CP",  # out-of-school rate: primary, lower secondary age
        "OFST.1.CP",  # out-of-school children of primary age (number)
        "GER.1", "GER.2", "GER.3", "GER.5T8",  # gross enrolment ratio by level
        "NERT.1.CP",  # total net enrolment rate, primary
        "LR.AG15T99", "LR.AG15T24",  # adult and youth literacy rate
        "MATH.PRIMARY", "READ.PRIMARY",  # minimum proficiency, end of primary
        "MATH.LOWERSEC", "READ.LOWERSEC",  # minimum proficiency, end of lower secondary
        "PTRHC.1", "PTRHC.2",  # pupil-teacher ratio
        "TRTP.1",  # trained teachers, primary
        "XGDP.FSGOV",  # government education spending, % of GDP
        "XGOVEXP.IMF",  # education spending, % of government spending
        "XGDP.5T8.FSGOV",  # government tertiary spending, % of GDP
        "EA.3T8.AG25T99",  # attainment: upper secondary or higher, 25+
        "OE.5T8.40510", "MOR.5T8.40510",  # outbound mobile tertiary students, ratio
        "CE.RA.CULOCC1.1.OV.ILOSTAT.1",  # persons employed in cultural occupations (%)
        "HEXPCSTPPPCAP.HER", "HEXPCSTPPPCAP.HER.PU",  # heritage spending per capita
        "EXPGDP.TOT",  # GERD, % of GDP
        "RESDEN.INHAB.TFTE",  # researchers per million inhabitants
    )

    # --- catalogue search and check (assistant) ---------------------------------------------

    def _definitions(self, client: httpx.Client) -> list[dict]:
        body = lookup.get_json(client, f"{API}/definitions/indicators",
                               headers={"Accept": "application/json"})
        if not isinstance(body, list):
            raise ValueError("UIS indicator definitions are not a list")
        return [d for d in body if isinstance(d, dict) and d.get("indicatorCode")]

    @staticmethod
    def _years(d: dict) -> dict:
        line = (d.get("dataAvailability") or {}).get("timeLine") or {}
        return line if isinstance(line, dict) else {}

    def search(self, client: httpx.Client, query: str, key=None) -> list[dict]:
        ws = lookup.words(query)
        out = []
        for d in self._definitions(client):
            if lookup.matches(ws, d.get("name"), d["indicatorCode"]):
                years = self._years(d)
                coverage = (f"{years['min']}-{years['max']}"
                            if years.get("min") and years.get("max") else None)
                out.append(lookup.entry(d["indicatorCode"], d.get("name"), None, coverage))
                if len(out) == lookup.MAX_RESULTS:
                    break
        return out

    def check(self, client: httpx.Client, series_id: str, key=None) -> dict:
        for d in self._definitions(client):
            if d["indicatorCode"] == series_id:
                return lookup.checked(d.get("name"), self._years(d).get("max"), None,
                                      fetched=False)
        return lookup.not_found("unknown id")

    # --- download ------------------------------------------------------------------------

    def download(self, client: httpx.Client, dest: Path, series: list[str]) -> None:
        version = self._version(client)
        results: dict[str, dict] = {}
        failed: dict[str, str] = {}
        in_a_row = 0  # retryable series failures (5xx, 429, transport) one after another
        for sid in series:
            entry, reason, retryable = self._series(client, sid, version)
            in_a_row = in_a_row + 1 if retryable else 0
            if in_a_row >= UNREACHABLE_AFTER:
                raise RuntimeError(f"UIS unreachable ({UNREACHABLE_AFTER} series in a row "
                                   f"failed, last: {reason})")
            if reason is not None:
                failed[sid] = reason
            else:
                results[sid] = entry
        part = dest.with_name(dest.name + ".part")
        with gzip.open(part, "wt", encoding="utf-8") as f:
            json.dump({"format": FORMAT, "version": version, "series": list(series),
                       "results": results, "failed": failed}, f)
        os.replace(part, dest)

    def _get(self, client: httpx.Client, path: str,
             params: list | None = None) -> tuple[int | str, object]:
        """(200, body), (status, None) for an HTTP error (a redirect included: never
        followed), or (exception type name, None) for a transport failure. A 5xx, 429 or
        transport failure is tried once more after RETRY_PAUSE."""
        for attempt in (0, 1):
            try:
                resp = client.get(f"{API}/{path}", params=params, headers=HEADERS,
                                  timeout=TIMEOUT, follow_redirects=False)
            except httpx.HTTPError as e:
                outcome: int | str = type(e).__name__
            else:
                outcome = resp.status_code
            if not (attempt == 0 and _retryable(outcome)):
                break
            if self.RETRY_PAUSE:
                time.sleep(self.RETRY_PAUSE)
        if isinstance(outcome, str):
            return outcome, None
        if resp.status_code != 200:
            return resp.status_code, None
        try:
            return 200, resp.json()
        except ValueError:
            raise ValueError("UIS answered HTTP 200 with something that is not JSON") from None

    def _version(self, client: httpx.Client) -> str:
        status, body = self._get(client, "versions/default")
        if isinstance(status, str):
            raise RuntimeError(f"UIS request failed ({status})")
        if status != 200:
            raise RuntimeError(f"UIS HTTP {status}")
        version = body.get("version") if isinstance(body, dict) else None
        if not isinstance(version, str) or not version.strip():
            raise ValueError("UIS default version answer lacks a version")
        return version

    def _series(self, client: httpx.Client, sid: str,
                version: str) -> tuple[dict | None, str | None, bool]:
        """(entry, None, False) or (None, reason, retryable) for a series that failed on its
        own; raises for a failure of the whole run."""
        params = [("indicator", sid), ("geoUnitType", "NATIONAL"),
                  ("indicatorMetadata", "true"), ("version", version)]
        status, body = self._get(client, "data/indicators", params)
        if isinstance(status, str):  # transport failure, twice: only this series fails
            return None, status, True
        if status != 200:  # 400 (over 100,000 records), 404, a 3xx, or a 5xx twice
            return None, f"HTTP {status}", _retryable(status)
        if not isinstance(body, dict) or not isinstance(body.get("records"), list):
            raise ValueError("UIS data answer lacks records")
        hints = body.get("hints") if isinstance(body.get("hints"), list) else []
        records = [r for r in body["records"]
                   if isinstance(r, dict) and r.get("indicatorId") == sid]
        if not records:
            unknown = any(isinstance(h, dict) and h.get("code") == UNKNOWN_HINT for h in hints)
            return None, ("unknown id" if unknown else "no rows"), False
        name = None
        for m in body.get("indicatorMetadata") or []:
            if isinstance(m, dict) and m.get("indicatorCode") == sid and m.get("name"):
                name = str(m["name"]).strip()
        rows = [[r.get("geoUnit"), r.get("year"), r.get("value"), r.get("magnitude")]
                for r in records]
        return {"name": name, "rows": rows}, None, False

    # --- parse ---------------------------------------------------------------------------

    def parse(self, raw: Path) -> ParseResult:
        try:
            with gzip.open(raw, "rt", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, EOFError, ValueError, UnicodeDecodeError):
            raise ValueError("not a UIS raw file (not gzipped JSON)") from None
        if not (isinstance(data, dict) and data.get("format") == FORMAT
                and isinstance(data.get("series"), list)
                and isinstance(data.get("results"), dict)
                and isinstance(data.get("failed"), dict)):
            raise ValueError("not a UIS raw file (missing format, series, results or failed)")
        series = [str(s) for s in data["series"]]
        results, failed = data["results"], {str(k): str(v) for k, v in data["failed"].items()}
        rows: list[RawRow] = []
        metas: list[IndicatorMeta] = []
        warnings: list[str] = []
        for sid in series:
            if sid in failed:
                continue
            entry = results.get(sid)
            if not isinstance(entry, dict):
                failed[sid] = "missing from raw file"
                continue
            got: list[RawRow] = []
            no_country = 0
            for v in entry.get("rows") or []:
                row = self._row(sid, v)
                if row is None:
                    continue
                if not row.country:
                    no_country += 1
                    continue
                got.append(row)
            if not got:
                failed[sid] = "no rows"
                continue
            rows.extend(got)
            if no_country:
                warnings.append(f"{sid}: {no_country} rows without a country skipped")
            if entry.get("name"):  # no name: send no metadata, keep the stored name
                metas.append(IndicatorMeta(code=sid, name=str(entry["name"])))
        version = data.get("version")
        result = ParseResult(rows=rows, complete=True, indicators=metas,
                             vintage=f"UIS data version {version}" if version else None,
                             warnings=warnings)
        return curated.apply_series_failures(result, failed, series)

    @staticmethod
    def _row(sid: str, v: list) -> RawRow | None:
        if not isinstance(v, list) or len(v) != 4:
            raise ValueError("UIS raw row has the wrong shape")
        geo, year, value, magnitude = v
        if not isinstance(year, (int, float)):
            return None
        if magnitude in TEXT_MAGNITUDES:
            value = magnitude
        if value is None:
            return None
        return RawRow(dataset=sid, indicator=sid, country=str(geo or ""), period=str(int(year)),
                      value=value)
