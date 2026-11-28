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
  "NextPageUrl", "Result": [event, ...]}; pages are numbered from 1 (the docs' examples use
  page=1 first). The docs warn that a page far out of bounds may give a server error, so the
  connector iterates 1..TotalPages. No maximum page size is documented; 1000 is used, and the
  total count is checked, so a server-side cap cannot pass silently.
- Event fields used: country (name), date_start (YYYY-MM-DD), type_of_violence (1 state-based,
  2 non-state, 3 one-sided) and best (best fatality estimate).
- Quota: 5,000 requests per day (errors count). GED 26.1 has about 418,000 events, so a run
  is about 420 requests.
- Licence: all UCDP datasets are free and CC BY 4.0, citing the dataset publications
  (https://ucdp.uu.se/downloads/).

Design choices:
- Every page failure (HTTP error, non-JSON body, missing fields, an empty page, a TotalCount
  or TotalPages that changes mid-run, or fewer events than TotalCount) fails the run; there is
  no partial result.
- Each page is streamed to disk; the raw file keeps only [country, date_start,
  type_of_violence, best] per event (see app/connectors/events.py), gzip-compressed.
- Rows: dataset "UCDP-GED", country = the UCDP country name as written (no ISO3 in GED),
  period = YYYY-MM of date_start; indicators events, fatalities and events_/fatalities_
  state_based, non_state, one_sided (a type with no events in that month gives no row).
- No real response could be recorded without a token: the test fixtures are built from the
  documented example event (apidocs page) and the documented page envelope.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from app.connectors.base import IndicatorMeta, ParseResult
from app.connectors.events import RawWriter, aggregate_raw, as_count, check_event, fetch_json

VERSION = "26.1"
URL = f"https://ucdpapi.pcr.uu.se/api/gedevents/{VERSION}"
PAGE_SIZE = 1000
MAX_PAGES = 5000  # the daily quota; anything above it is not a real page count
DATASET = "UCDP-GED"
TYPES = {1: "state_based", 2: "non_state", 3: "one_sided"}
TYPE_NAMES = {"state_based": "state-based violence", "non_state": "non-state conflict",
              "one_sided": "one-sided violence"}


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


class UcdpGed:
    slug = "ucdp-ged"
    name = "UCDP Georeferenced Event Dataset"
    attribution = ("Source: UCDP Georeferenced Event Dataset (GED) Global version "
                   f"{VERSION}, Uppsala Conflict Data Program (CC BY 4.0)")
    area = "military"
    access = "api"
    raw_suffix = ".jsonl.gz"
    requires_key = True
    credential_hosts = ("ucdpapi.pcr.uu.se",)

    def download(self, client: httpx.Client, dest: Path) -> None:
        part = dest.with_name(dest.name + ".page")
        writer = None
        ok = False
        try:
            page, total, pages = 1, None, None
            while True:
                body = fetch_json(client, URL, {"pagesize": PAGE_SIZE, "page": page}, part,
                                  f"UCDP API page {page}")
                t, p, result = self._envelope(body, page)
                if total is None:
                    total, pages = t, p
                    writer = RawWriter(dest, {"source": self.slug, "version": VERSION,
                                              "total": total})
                elif (t, p) != (total, pages):
                    raise ValueError("UCDP API: the result set changed during the run")
                for ev in result:
                    if not isinstance(ev, dict):
                        raise ValueError(f"UCDP API page {page}: unexpected event")
                    country, date = check_event(ev.get("country"), ev.get("date_start"),
                                                f"UCDP API page {page}")
                    _type_code(ev.get("type_of_violence"))
                    writer.event(country, date, int(ev["type_of_violence"]),
                                 as_count(ev.get("best"), "UCDP fatalities (best)"))
                if page >= pages:
                    break
                page += 1
            if writer.count != total:
                raise ValueError(f"UCDP API returned {writer.count} of {total} events")
            ok = True
        finally:
            if writer is not None:
                writer.close(ok)
            part.unlink(missing_ok=True)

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
        return ParseResult(rows=rows, complete=True, indicators=_indicators(),
                           vintage=f"UCDP GED {header.get('version')}")
