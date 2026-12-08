"""FRED (Federal Reserve Bank of St. Louis) API connector: a curated list of series, keyed.

Verified 2026-11-28 (docs at fred.stlouisfed.org/docs/api/, live calls without a key):
- Endpoints: https://api.stlouisfed.org/fred/series (metadata: title, units, frequency,
  seasonal adjustment, last_updated, in ``seriess[0]``) and
  https://api.stlouisfed.org/fred/series/observations (``observations``: date and value as
  text). ``file_type=json``. Defaults for realtime_start/realtime_end (today) are used, so
  each run reads the current vintage.
- Auth: the ``api_key`` query parameter (32 lowercase alphanumerics), required on every
  call. It is the user's own key: requires_key, and only api.stlouisfed.org gets it.
- Errors are JSON ``{"error_code": N, "error_message": "..."}`` with the HTTP status. Live:
  no key and an unregistered key both answer **HTTP 400** (not 401/403), with messages
  "Variable api_key is not set." and "The value for variable api_key is not registered.".
  A 400 whose message names api_key is therefore treated as a rejected key
  (base.KeyRejected), and 401/403 too. An unknown series id answers 400 "The series does
  not exist." (docs; not seen live, which needs a key): that series fails on its own.
- Paging: observations take ``limit`` (1-100000, default 100000) and ``offset``; the answer
  carries ``count``. Pages are followed until ``count`` is reached; a short or failed page
  fails the run (never a silent partial series).
- Rate limit: 120 requests a minute, then 429 and possibly a temporary block. Two requests
  per series with a pause between requests keeps a run of the default list well under it.
  On a 429 the request is retried once after Retry-After seconds (capped at 30; 30 when the
  header is missing); a second 429 fails that series (incomplete run; on a later page of a
  paged series, the run fails, as for any failed page).
- Missing values are ``"."``.
- Terms (fred.stlouisfed.org/docs/api/terms_of_use.html): use needs a registered key; data
  series may be owned by third parties (copyrighted ones say "Copyright" in their notes);
  no replicating FRED's user experience; no unreasonable bandwidth. Automated API access is
  the intended use.
- DEFAULT_SERIES: each id checked to exist and be current on fred.stlouisfed.org/series/<id>
  (2026-11-28): GDP in current US$ (World Bank, annual) for the 19 G20 countries; CPI
  inflation (World Bank, annual) for the six largest economies; the US unemployment rate and
  the OECD harmonised monthly unemployment rate for the other G7 countries.

Catalogue search and check (Claude assistant; connectors/search.py), 2026-12-08: no key is
available here, so the shapes come from the examples in FRED's API docs
(fred.stlouisfed.org/docs/api/fred/series_search.html and series_observations.html, read
2026-12-08); a live call without a key answered HTTP 400 "Variable api_key is not set.".
- search: ``/fred/series/search?search_text=<q>&limit=20`` (``seriess``: id, title, units,
  frequency, observation_start/end).
- check: ``/fred/series`` (title), then ``/fred/series/observations?sort_order=desc&limit=1``
  (the latest observation only).
Without a key both raise search.NeedsKey before any request. A 400 naming api_key, 401 or 403
raises KeyRejected; the key never appears in an error.

Rows: dataset and indicator are the series id; country is ISO3 where the id says it (the
defaults all do), else the "for <Country>" part of the title, else empty. Periods follow the
series frequency: 2025, 2025-Q3, 2025-10, or the date.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import httpx

from app.connectors import curated
from app.connectors import search as lookup
from app.connectors.base import IndicatorMeta, KeyRejected, ParseResult
from app.core.canonical import RawRow

API = "https://api.stlouisfed.org/fred"
HEADERS = {"User-Agent": "KPI-Monitor/1.0"}
FORMAT = "kpi-fred-1"

_G20_ISO2 = {
    "US": "USA", "CN": "CHN", "JP": "JPN", "DE": "DEU", "IN": "IND", "GB": "GBR", "FR": "FRA",
    "BR": "BRA", "IT": "ITA", "CA": "CAN", "RU": "RUS", "KR": "KOR", "AU": "AUS", "MX": "MEX",
    "ID": "IDN", "SA": "SAU", "TR": "TUR", "AR": "ARG", "ZA": "ZAF",
}
_ISO2 = {**_G20_ISO2, "NO": "NOR", "ES": "ESP", "NL": "NLD", "CH": "CHE", "SE": "SWE",
         "AT": "AUT", "BE": "BEL", "PL": "POL", "IE": "IRL", "DK": "DNK", "FI": "FIN",
         "PT": "PRT", "GR": "GRC", "NZ": "NZL", "IL": "ISR", "CL": "CHL", "CO": "COL",
         "CZ": "CZE", "HU": "HUN"}
_PATTERNS = (
    (re.compile(r"^MKTGDP([A-Z]{2})A646NWDB$"), "iso2"),  # World Bank GDP, current US$
    (re.compile(r"^FPCPITOTLZG([A-Z]{3})$"), "iso3"),  # World Bank CPI inflation
    (re.compile(r"^LRHUTTTT([A-Z]{2})M156S$"), "iso2"),  # OECD harmonised unemployment
)
_US = {"GDPC1", "GDP", "CPIAUCSL", "UNRATE", "FEDFUNDS", "PAYEMS", "PCEPI", "INDPRO"}
_FOR = re.compile(r" for (?:the )?(.+)$")

_PERIOD = {
    "A": lambda d: d[:4],
    "Q": lambda d: f"{d[:4]}-Q{(int(d[5:7]) - 1) // 3 + 1}",
    "M": lambda d: d[:7],
}


MAX_RETRY_AFTER = 30.0  # seconds; also the wait when a 429 gives no usable Retry-After


def _retry_after(resp: httpx.Response) -> float:
    ra = resp.headers.get("Retry-After", "").strip()
    return min(float(ra), MAX_RETRY_AFTER) if ra.isdigit() else MAX_RETRY_AFTER


class Fred:
    slug = "fred"
    name = "FRED (St. Louis Fed)"
    area = "economic"
    access = "api"
    raw_suffix = ".json"
    attribution = "Source: FRED, Federal Reserve Bank of St. Louis"
    requires_key = True
    credential_hosts = ("api.stlouisfed.org",)
    DEFAULT_SERIES: tuple[str, ...] = (
        *(f"MKTGDP{c}A646NWDB" for c in _G20_ISO2),
        *(f"FPCPITOTLZG{c}" for c in ("USA", "CHN", "DEU", "JPN", "IND", "GBR")),
        "UNRATE",
        *(f"LRHUTTTT{c}M156S" for c in ("JP", "DE", "GB", "FR", "IT", "CA")),
    )
    PAUSE = 0.6  # seconds between requests (limit 120/min)
    LIMIT = 100_000  # observations per page (the API maximum)

    # --- download ------------------------------------------------------------------------

    def download(self, client: httpx.Client, dest: Path, series: list[str]) -> None:
        results: dict[str, dict] = {}
        failed: dict[str, str] = {}
        for sid in series:
            meta, reason = self._meta(client, sid)
            if reason is None:
                obs, reason = self._observations(client, sid)
            if reason is not None:
                failed[sid] = reason
                continue
            results[sid] = {"meta": meta, "observations": obs}
        part = dest.with_name(dest.name + ".part")
        with open(part, "w", encoding="utf-8") as f:
            json.dump({"format": FORMAT, "series": list(series), "results": results,
                       "failed": failed}, f)
        os.replace(part, dest)

    def _get(self, client: httpx.Client, path: str, params: dict) -> tuple[dict | None, str | None]:
        """One API call: (JSON body, None), or (None, per-series reason). Raises for a
        failure of the whole run. Never lets URL or exception text out (the key is in it)."""
        for attempt in (0, 1):
            if self.PAUSE:
                time.sleep(self.PAUSE)
            try:
                resp = client.get(f"{API}/{path}", params={**params, "file_type": "json"},
                                  headers=HEADERS)
            except httpx.HTTPError as e:
                raise RuntimeError(f"FRED request failed ({type(e).__name__})") from None
            if resp.status_code != 429:
                break
            if attempt:  # a second 429 in a row: this series fails, the run goes on
                return None, "HTTP 429"
            time.sleep(_retry_after(resp))  # back off once
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code in (401, 403):  # the pipeline reports it as key rejected
            raise RuntimeError(f"FRED HTTP {resp.status_code}")
        message = str(body.get("error_message", "")) if isinstance(body, dict) else ""
        if resp.status_code == 400:
            if "api_key" in message:
                raise KeyRejected(400)
            if "does not exist" in message:
                return None, "unknown id"
            return None, "HTTP 400"
        if resp.status_code == 404:
            return None, "HTTP 404"
        if resp.status_code != 200:
            raise RuntimeError(f"FRED HTTP {resp.status_code}")
        if not isinstance(body, dict):
            raise ValueError("FRED answered HTTP 200 with something that is not JSON")
        return body, None

    def _meta(self, client, sid) -> tuple[dict | None, str | None]:
        body, reason = self._get(client, "series", {"series_id": sid})
        if reason is not None:
            return None, reason
        seriess = body.get("seriess")
        if not isinstance(seriess, list) or not seriess or not isinstance(seriess[0], dict):
            return None, "no series metadata"
        s = seriess[0]
        keep = ("title", "units", "frequency", "frequency_short", "seasonal_adjustment",
                "last_updated")
        return {k: s.get(k) for k in keep}, None

    def _observations(self, client, sid) -> tuple[list | None, str | None]:
        out: list[list] = []
        offset = 0
        while True:
            body, reason = self._get(client, "series/observations",
                                     {"series_id": sid, "limit": self.LIMIT, "offset": offset})
            if reason is not None:
                if offset:  # a page after the first failing: the run fails, not the series
                    raise RuntimeError(f"FRED paging failed ({reason})")
                return None, reason
            page = body.get("observations")
            count = body.get("count")
            if not isinstance(page, list) or not isinstance(count, int):
                raise ValueError("FRED observations answer lacks observations or count")
            for o in page:
                if not isinstance(o, dict) or "date" not in o or "value" not in o:
                    raise ValueError("FRED observation lacks date or value")
                out.append([str(o["date"]), str(o["value"])])
            offset += len(page)
            if offset >= count:
                return out, None
            if not page:
                raise ValueError(f"FRED stopped paging at {offset} of {count} observations")

    # --- catalogue search and check (assistant) ---------------------------------------------

    def _lookup(self, client: httpx.Client, path: str, params: dict, key: str | None) -> dict:
        """One catalogue call. Raises NeedsKey, KeyRejected, httpx.HTTPStatusError; returns
        the JSON body, or {"_unknown": True} for an unknown series."""
        if not key:
            raise lookup.NeedsKey()
        resp = lookup.get(client, f"{API}/{path}",
                          params={**params, "api_key": key, "file_type": "json"})
        try:
            body = resp.json()
        except ValueError:
            body = None
        message = str(body.get("error_message", "")) if isinstance(body, dict) else ""
        if resp.status_code in (401, 403) or (resp.status_code == 400 and "api_key" in message):
            raise KeyRejected(resp.status_code)
        if resp.status_code == 400 and "does not exist" in message:
            return {"_unknown": True}
        resp.raise_for_status()
        if not isinstance(body, dict):
            raise ValueError("FRED answered with something that is not JSON")
        return body

    def search(self, client: httpx.Client, query: str, key: str | None = None) -> list[dict]:
        body = self._lookup(client, "series/search",
                            {"search_text": query, "limit": lookup.MAX_RESULTS}, key)
        out = []
        for s in body.get("seriess") or []:
            if not isinstance(s, dict) or not s.get("id"):
                continue
            years = "-".join(str(s[k])[:4] for k in ("observation_start", "observation_end")
                             if s.get(k))
            coverage = ", ".join(x for x in (years, str(s.get("frequency") or "")) if x)
            out.append(lookup.entry(s["id"], s.get("title"), s.get("units"), coverage))
        return out[:lookup.MAX_RESULTS]

    def check(self, client: httpx.Client, series_id: str, key: str | None = None) -> dict:
        body = self._lookup(client, "series", {"series_id": series_id}, key)
        seriess = body.get("seriess")
        if body.get("_unknown") or not isinstance(seriess, list) or not seriess:
            return lookup.not_found("unknown id")
        name = seriess[0].get("title") if isinstance(seriess[0], dict) else None
        body = self._lookup(client, "series/observations",
                            {"series_id": series_id, "sort_order": "desc", "limit": 1}, key)
        obs = body.get("observations") or []
        if not obs or not isinstance(obs[0], dict):
            return lookup.not_found("no observations", name)
        value = str(obs[0].get("value", ""))
        return lookup.checked(name, obs[0].get("date"),
                              None if value.strip() in (".", "") else value)

    # --- parse ---------------------------------------------------------------------------

    def country_for(self, sid: str, title: str) -> str:
        if sid in _US:
            return "USA"
        for pattern, kind in _PATTERNS:
            m = pattern.match(sid)
            if m:
                code = m.group(1)
                if kind == "iso3":
                    return code
                if code in _ISO2:
                    return _ISO2[code]
        m = _FOR.search(title or "")
        return m.group(1).strip() if m else ""

    def parse(self, raw: Path) -> ParseResult:
        try:
            data = json.loads(Path(raw).read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("not a FRED raw file (not JSON)") from None
        if not (isinstance(data, dict) and isinstance(data.get("series"), list)
                and isinstance(data.get("results"), dict)
                and isinstance(data.get("failed"), dict)):
            raise ValueError("not a FRED raw file (missing series, results or failed)")
        series = [str(s) for s in data["series"]]
        results, failed = data["results"], dict(data["failed"])
        rows: list[RawRow] = []
        metas: list[IndicatorMeta] = []
        updated: list[str] = []
        for sid in series:
            if sid in failed:
                continue
            entry = results.get(sid)
            if not isinstance(entry, dict):
                failed[sid] = "missing from raw file"
                continue
            meta = entry.get("meta") or {}
            title = str(meta.get("title") or sid)
            country = self.country_for(sid, title)
            to_period = _PERIOD.get(str(meta.get("frequency_short") or ""), lambda d: d)
            got = [RawRow(dataset=sid, indicator=sid, country=country, period=to_period(d),
                          value=v)
                   for d, v in entry.get("observations") or [] if v.strip() not in (".", "")]
            if not got:
                failed[sid] = "no observations"
                continue
            rows.extend(got)
            desc = "; ".join(str(meta[k]) for k in ("frequency", "seasonal_adjustment")
                             if meta.get(k))
            metas.append(IndicatorMeta(code=sid, name=title, unit=meta.get("units") or None,
                                       description=desc or None))
            if meta.get("last_updated"):
                updated.append(str(meta["last_updated"])[:10])
        result = ParseResult(rows=rows, complete=True, indicators=metas,
                             vintage=f"FRED (latest update {max(updated)})" if updated else None)
        return curated.apply_series_failures(result, failed, series)
