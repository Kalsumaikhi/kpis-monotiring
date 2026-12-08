"""UCDP Georeferenced Event Dataset (GED), aggregated per country x month (spec §5.2).

Verified 2026-11-28 against https://ucdp.uu.se/apidocs/ and with curl:
- The API now needs an access token: an anonymous GET of
  https://ucdpapi.pcr.uu.se/api/gedevents/25.1?pagesize=1 returns 401 with
  "API token required. Add header: x-ucdp-access-token: <your-token>". Tokens are free and
  issued on request by e-mail to the API maintainer. So the source is keyed
  (`requires_key`): the user adds a header key named `x-ucdp-access-token` in Settings → Keys.
- GET https://ucdpapi.pcr.uu.se/api/gedevents/<version>?pagesize=<n>&page=<n>. A version is
  required on every call; the latest GED is 26.1 (the yearly release, events 1989 to 2025).
  The monthly "GED Candidate" releases (26.0.x) are not used.
- Paging is required. Each page is {"TotalCount", "TotalPages", "PreviousPageUrl",
  "NextPageUrl", "Result": [event, ...]}. Pages are numbered from 1: the docs' example call
  without a page parameter answers PreviousPageUrl ...page=0 and NextPageUrl ...page=2, and
  their Python example starts at page=1. The docs warn that a page far out of bounds may give
  a server error, so the connector iterates 1..TotalPages. No maximum page size is documented.
- Event fields used: id, country (name), date_start (YYYY-MM-DD), type_of_violence
  (1 state-based, 2 non-state, 3 one-sided) and best (best fatality estimate).
- Quota: 5,000 requests per day (errors count). GED 26.1 has about 418,000 events, so a run
  is about 420 requests of 1000 events.
- Licence: all UCDP datasets are free and CC BY 4.0. Please cite (ucdp.uu.se/downloads,
  checked 2026-12-02): Davies, Pettersson & Öberg (2026), "Organized violence 1989–2025, and
  violent political protests", Journal of Peace Research; and Sundberg & Melander (2013),
  "Introducing the UCDP Georeferenced Event Dataset", Journal of Peace Research 50(4).

Design choices:
- Version: DEFAULT_VERSION unless Source.config["version"] (set through PATCH
  /api/sources/ucdp-ged, or the Settings field) names another, matching VERSION_PATTERN. After
  the pages, one request asks for <major+1>.1?pagesize=1; a 200 with events records a warning
  that the newer release exists (never a switch, never an incomplete run). Any other answer
  (a 401/403 included: the request is marked kpi_key_reject_exempt, and a redirect, which is
  not followed) only skips the check.
- Every page failure fails the run, with no partial result: an HTTP error, a non-JSON body,
  missing fields, an empty page, page 1's NextPageUrl not pointing at page 2 (numbering), a
  TotalPages other than ceil(TotalCount / page size) (a server-side page-size cap: caught
  after page 1, before the quota is spent), totals that change mid-run, fewer events than
  TotalCount, or (at parse) repeated event ids.
- Each page is streamed to disk; the raw file keeps only [id, country, date_start,
  type_of_violence, best] per event (see app/connectors/events.py), gzip-compressed.
- Rows: dataset "UCDP-GED", country = the UCDP country name as written (no ISO3 in GED),
  period = YYYY-MM of date_start; indicators events, fatalities and events_/fatalities_
  state_based, non_state, one_sided (a type with no events in that month gives no row).
- vintage = "GED version <v>"; the dashboard's attribution line shows it
  (attribution_needs_vintage), so the attribution follows the version in use.
- No real response could be recorded without a token: the test fixtures are built from the
  documented example event (apidocs page) and the documented page envelope.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

import httpx

from app.connectors.base import IndicatorMeta, ParseResult
from app.connectors.events import (USER_AGENT, RawWriter, aggregate_raw, as_count,
                                   check_event, fetch_json)

DEFAULT_VERSION = "26.1"
VERSION_PATTERN = re.compile(r"\d{1,3}\.\d{1,3}")
BASE = "https://ucdpapi.pcr.uu.se/api/gedevents/"
PAGE_SIZE = 1000
MAX_PAGES = 5000  # the daily quota; anything above it is not a real page count
DATASET = "UCDP-GED"
TYPES = {1: "state_based", 2: "non_state", 3: "one_sided"}
TYPE_NAMES = {"state_based": "state-based violence", "non_state": "non-state conflict",
              "one_sided": "one-sided violence"}


def check_version(v) -> str:
    if not isinstance(v, str) or not VERSION_PATTERN.fullmatch(v):
        raise ValueError("UCDP GED version must look like 26.1")
    return v


def _type_code(v) -> str:
    try:
        return TYPES[int(v)]
    except (KeyError, TypeError, ValueError):
        raise ValueError("UCDP GED: unknown type_of_violence") from None


def _indicators() -> list[IndicatorMeta]:
    out = [
        IndicatorMeta("events", "Events (UCDP GED)", "events",
                      "Number of UCDP GED events per country and month (by start date)"),
        IndicatorMeta("fatalities", "Fatalities, best estimate (UCDP GED)", "deaths",
                      "Sum of the best fatality estimates of the month's events"),
    ]
    for code, label in TYPE_NAMES.items():
        out.append(IndicatorMeta(f"events_{code}", f"Events: {label} (UCDP GED)", "events"))
        out.append(IndicatorMeta(f"fatalities_{code}", f"Fatalities: {label} (UCDP GED)",
                                 "deaths"))
    return out


def _page_param(url) -> int | None:
    """The (last) page parameter of a NextPageUrl, or None."""
    if not isinstance(url, str) or not url:
        return None
    try:
        values = httpx.URL(url).params.get_list("page")
    except Exception:  # noqa: BLE001 - any unparsable link is "no page number"
        return None
    return int(values[-1]) if values and values[-1].isdigit() else None


class UcdpGed:
    slug = "ucdp-ged"
    name = "UCDP Georeferenced Event Dataset"
    attribution = ("Source: UCDP Georeferenced Event Dataset (GED), Uppsala Conflict Data "
                   "Program (CC BY 4.0); Sundberg & Melander 2013; Davies, Pettersson & "
                   "Öberg 2026")
    attribution_needs_vintage = True
    area = "military"
    access = "api"
    raw_suffix = ".jsonl.gz"
    requires_key = True
    credential_hosts = ("ucdpapi.pcr.uu.se",)
    default_cron = "23 4 2 * *"  # monthly: a GED release is fixed once published
    takes_config = True  # the pipeline passes config= (for config["version"])
    DEFAULT_VERSION = DEFAULT_VERSION
    VERSION_PATTERN = VERSION_PATTERN

    def download(self, client: httpx.Client, dest: Path, config: dict | None = None) -> None:
        version = check_version((config or {}).get("version", DEFAULT_VERSION))
        url = BASE + version
        part = dest.with_name(dest.name + ".page")
        writer = None
        ok = False
        try:
            page, total, pages = 1, None, None
            while True:
                body = fetch_json(client, url, {"pagesize": PAGE_SIZE, "page": page}, part,
                                  f"UCDP API page {page}")
                t, p, result = self._envelope(body, page)
                if total is None:
                    total, pages = t, p
                    self._check_paging(body, total, pages)
                    writer = RawWriter(dest, {"source": self.slug, "version": version,
                                              "total": total})
                elif (t, p) != (total, pages):
                    raise ValueError("UCDP API: the result set changed during the run")
                for ev in result:
                    if not isinstance(ev, dict):
                        raise ValueError(f"UCDP API page {page}: unexpected event")
                    eid = ev.get("id")
                    if not isinstance(eid, int) or isinstance(eid, bool):
                        raise ValueError(f"UCDP API page {page}: event without an id")
                    country, date = check_event(ev.get("country"), ev.get("date_start"),
                                                f"UCDP API page {page}")
                    _type_code(ev.get("type_of_violence"))
                    writer.event(eid, country, date, int(ev["type_of_violence"]),
                                 as_count(ev.get("best"), "UCDP fatalities (best)"))
                if page >= pages:
                    break
                page += 1
            if writer.count != total:
                raise ValueError(f"UCDP API returned {writer.count} of {total} events")
            newer = self._newer(client, version, part)
            if newer:
                writer.extra["newer"] = newer
            ok = True
        finally:
            if writer is not None:
                writer.close(ok)
            part.unlink(missing_ok=True)

    @staticmethod
    def _check_paging(body: dict, total: int, pages: int) -> None:
        if pages > 1 and _page_param(body.get("NextPageUrl")) != 2:
            raise ValueError("UCDP API: unexpected page numbering (NextPageUrl of page 1 is "
                             "not page 2)")
        if pages != math.ceil(total / PAGE_SIZE):
            raise ValueError(f"UCDP API: {pages} pages for {total} events does not match the "
                             f"page size {PAGE_SIZE} (a server-side cap?)")

    @staticmethod
    def _newer(client: httpx.Client, version: str, part: Path) -> str | None:
        """The next yearly release when the API already serves it (one request), else None."""
        nxt = f"{int(version.split('.')[0]) + 1}.1"
        try:
            # Still keyed (the API needs the token), but exempt from key rejection: a 401/403
            # here (e.g. for a release that doesn't exist yet) only skips the check.
            with client.stream("GET", BASE + nxt, params={"pagesize": 1}, timeout=60,
                               headers={"User-Agent": USER_AGENT},
                               follow_redirects=False,
                               extensions={"kpi_key_reject_exempt": True}) as resp:
                if resp.status_code != 200:
                    return None
                with part.open("wb") as f:
                    for chunk in resp.iter_bytes(1 << 16):
                        f.write(chunk)
            with part.open("rb") as f:
                body = json.load(f)
        except (httpx.HTTPError, ValueError, OSError):
            return None
        count = body.get("TotalCount") if isinstance(body, dict) else None
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            return nxt
        return None

    @staticmethod
    def _envelope(body, page: int) -> tuple[int, int, list]:
        if not isinstance(body, dict):
            raise ValueError(f"UCDP API page {page}: unexpected response")
        total, pages, result = body.get("TotalCount"), body.get("TotalPages"), body.get("Result")
        if not isinstance(total, int) or not isinstance(pages, int) \
                or not isinstance(result, list) or isinstance(total, bool):
            raise ValueError(f"UCDP API page {page}: unexpected response (format change?)")
        if total <= 0 or not 0 < pages <= MAX_PAGES:
            raise ValueError(f"UCDP API page {page}: no events or implausible page count")
        if not result:
            raise ValueError(f"UCDP API page {page} of {pages} is empty")
        return total, pages, result

    def parse(self, raw: Path) -> ParseResult:
        header, rows = aggregate_raw(raw, self.slug, DATASET, _type_code)
        if not rows:
            raise ValueError("UCDP raw file holds no events")
        warnings = []
        newer = header["extra"].get("newer")
        if isinstance(newer, str) and VERSION_PATTERN.fullmatch(newer):
            # Not an "incomplete:" warning: the data of the version in use is complete.
            warnings.append(f"UCDP GED {newer} is available; switch in Settings")
        return ParseResult(rows=rows, complete=True, indicators=_indicators(),
                           vintage=f"GED version {header.get('version')}", warnings=warnings)
