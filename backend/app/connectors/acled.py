"""ACLED (Armed Conflict Location & Event Data), aggregated per country x month (spec §5.2).

Verified 2026-11-28 against https://acleddata.com/api-documentation/getting-started, .../acled-
endpoint, .../elements-acleds-api and the Terms and Conditions (EULA, Attribution Policy):
- Access needs a myACLED account. Scripts authenticate with OAuth (the old key + e-mail query
  parameters are gone): POST https://acleddata.com/oauth/token, form-encoded username (the
  account e-mail), password, grant_type=password, client_id=acled, scope=authenticated, gives
  {"token_type": "Bearer", "expires_in": 86400, "access_token", "refresh_token"}. Data requests
  send "Authorization: Bearer <access_token>". An anonymous GET of the data endpoint returns
  403 {"message": "Access denied: authentication required."} (curl, 2026-11-28).
  Documented errors: 400 invalid_grant (wrong e-mail or password at /oauth/token), 401 (bad
  token), 403 (consent or profile missing, or no API access).
- So the key is a "username and password" key in Settings → Keys: the myACLED e-mail as the
  username and the password as the secret. The pipeline calls `exchange_key` (base.py) to turn
  it into a short-lived bearer token before the download; the token, not the password, is what
  the key hook then sends to acleddata.com. The e-mail lives in the key, so no extra source
  setting is needed.
- Data: GET https://acleddata.com/api/acled/read?_format=json&fields=...&limit=...&cursor=...
  JSON envelope: status, success, last_update, count, messages, data, filename,
  data_query_restrictions, plus total_count with with_total=true. Default limit 5000 rows.
  Pagination is cursor based (offset paging is deprecated since 27 October 2026 except for
  monadic exports): start with cursor=0, pass each response's next_cursor, stop when it is null.
- Fields used: event_id_cnty (stable event id), event_date (YYYY-MM-DD), event_type, country,
  fatalities. export_type=dyadic (the default, pinned): one row per event.
- The docs: "count" is the number of rows of the page (null unless with_total=true) and
  "total_count" the number of events matching the query, so with_total=true is requested and
  total_count is the total (count is only checked against the page's rows).
- Terms: automated access is allowed only through the API (EULA 7.2), scraping is prohibited;
  ACLED must be credited as the source, with the access date (Attribution Policy). Data may not
  be redistributed or re-published as-is; the dashboard is for the licensee's own use.

Design choices:
- Every page failure (HTTP error, non-JSON body, status/success not 200/true, missing data, no
  total_count, a count that differs from the page's rows, a cursor that does not advance, a
  page with no rows but a next cursor, fewer events than total_count, or (at parse) repeated
  event ids) fails the run; there is no partial result.
- A token-endpoint 400/401 is "key rejected"; its 403 (consent or profile missing, no API
  access) says "ACLED account needs consent or API access (HTTP 403)".
- A non-empty data_query_restrictions (the account's tier limits the data) gives a warning
  naming the restriction keys; the run stays complete (it is all the account may see).
- Each page is streamed to disk; the raw file keeps only [event_id_cnty, country, event_date,
  event_type, fatalities] per event (see app/connectors/events.py), gzip-compressed, with the
  access date.
- Rows: dataset "ACLED", country = the ACLED country name as written (the API's iso is the
  numeric ISO 3166 code; no ISO3 mapping exists yet), period = YYYY-MM of event_date;
  indicators events, fatalities and events_/fatalities_<event type> (e.g. events_battles); a
  type with no events in that month gives no row; an unknown event type gets its own code.
- vintage = "accessed YYYY-MM-DD" (ACLED is a living dataset); the dashboard's attribution
  line shows it (attribution_needs_vintage), as ACLED's Attribution Policy asks.
- Schedule: weekly (default_cron), matching ACLED's weekly updates.
- No real response could be recorded without an account: the test fixtures use the documented
  JSON envelope and events from the documentation's example tables.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import httpx

from app.connectors.base import IndicatorMeta, KeyFailure, ParseResult
from app.connectors.events import (USER_AGENT, RawWriter, aggregate_raw, as_count,
                                   check_event, fetch_json)

TOKEN_URL = "https://acleddata.com/oauth/token"
URL = "https://acleddata.com/api/acled/read"
FIELDS = "event_id_cnty|event_date|event_type|country|fatalities"
PAGE_SIZE = 5000
MAX_PAGES = 10_000
DATASET = "ACLED"
EVENT_TYPES = ("Battles", "Explosions/Remote violence", "Violence against civilians",
               "Protests", "Riots", "Strategic developments")
NEEDS_BASIC = ("ACLED needs a username and password key: your myACLED e-mail as the username "
               "and your password as the secret")


def _type_code(v) -> str:
    code = re.sub(r"[^a-z0-9]+", "_", str(v).lower()).strip("_")
    if not code:
        raise ValueError("ACLED: event without an event_type")
    return code


def _indicators() -> list[IndicatorMeta]:
    out = [
        IndicatorMeta("events", "Events (ACLED)", "events",
                      "Number of ACLED events per country and month"),
        IndicatorMeta("fatalities", "Reported fatalities (ACLED)", "deaths",
                      "Sum of reported fatalities of the month's events"),
    ]
    for t in EVENT_TYPES:
        out.append(IndicatorMeta(f"events_{_type_code(t)}", f"Events: {t} (ACLED)", "events"))
        out.append(IndicatorMeta(f"fatalities_{_type_code(t)}", f"Fatalities: {t} (ACLED)",
                                 "deaths"))
    return out


class Acled:
    slug = "acled"
    name = "ACLED (Armed Conflict Location & Event Data)"
    attribution = "Source: ACLED (Armed Conflict Location & Event Data), www.acleddata.com"
    attribution_needs_vintage = True  # the line shows "(accessed <date>)", per ACLED's policy
    default_cron = "37 4 * * 3"  # weekly: ACLED updates its data weekly
    area = "military"
    access = "api"
    raw_suffix = ".jsonl.gz"
    requires_key = True
    credential_hosts = ("acleddata.com",)

    def exchange_key(self, client: httpx.Client, cred):
        """Turn the stored e-mail + password into a bearer token (OAuth password grant).
        `client` carries no key hooks. Returns the credential the key hook sends instead."""
        from app.credentials import Credential

        if cred.kind != "basic" or not cred.username:
            raise KeyFailure(NEEDS_BASIC)
        form = {"username": cred.username, "password": cred.secret, "grant_type": "password",
                "client_id": "acled", "scope": "authenticated"}
        try:
            r = client.post(TOKEN_URL, data=form, headers={"User-Agent": USER_AGENT},
                            timeout=60)
        except httpx.HTTPError as e:
            raise RuntimeError(f"ACLED sign-in failed ({type(e).__name__})") from None
        if r.status_code in (400, 401):
            raise KeyFailure(f"key rejected (HTTP {r.status_code})")
        if r.status_code == 403:
            raise KeyFailure("ACLED account needs consent or API access (HTTP 403)")
        if r.status_code != 200:
            raise RuntimeError(f"ACLED sign-in returned HTTP {r.status_code}")
        try:
            token = r.json()["access_token"]
        except (ValueError, KeyError, TypeError):
            token = None
        if not isinstance(token, str) or not token.strip():
            raise RuntimeError("ACLED sign-in: no access token in the response")
        return Credential(id=cred.id, name=cred.name, kind="header",
                          header_name="Authorization", prefix="Bearer", param_name=None,
                          username=None, secret=token.strip())

    def download(self, client: httpx.Client, dest: Path) -> None:
        part = dest.with_name(dest.name + ".page")
        accessed = datetime.now(timezone.utc).date().isoformat()
        writer = RawWriter(dest, {"source": self.slug, "accessed": accessed})
        restricted: set[str] = set()
        ok = False
        try:
            cursor, total, n = "0", None, 0
            while True:
                n += 1
                if n > MAX_PAGES:
                    raise ValueError("ACLED API: too many pages")
                params = {"_format": "json", "export_type": "dyadic", "fields": FIELDS,
                          "limit": PAGE_SIZE, "with_total": "true", "cursor": cursor}
                body = fetch_json(client, URL, params, part, f"ACLED API page {n}")
                data, nxt, t = self._envelope(body, n)
                if total is None:
                    total = t
                limits = body.get("data_query_restrictions")
                if isinstance(limits, dict):
                    restricted |= {str(k) for k, v in limits.items() if v}
                elif limits:
                    restricted.add("unspecified")
                for ev in data:
                    if not isinstance(ev, dict):
                        raise ValueError(f"ACLED API page {n}: unexpected event")
                    eid = ev.get("event_id_cnty")
                    if not isinstance(eid, str) or not eid.strip():
                        raise ValueError(f"ACLED API page {n}: event without an event_id_cnty")
                    country, date = check_event(ev.get("country"), ev.get("event_date"),
                                                f"ACLED API page {n}")
                    etype = ev.get("event_type")
                    if not isinstance(etype, str) or not etype.strip():
                        raise ValueError(f"ACLED API page {n}: event without an event_type")
                    writer.event(eid.strip(), country, date, etype.strip(),
                                 as_count(ev.get("fatalities"), "ACLED fatalities"))
                if nxt is None:
                    break
                if not data or str(nxt) == cursor:
                    raise ValueError(f"ACLED API page {n}: the cursor does not advance")
                cursor = str(nxt)
            if restricted:
                writer.extra["restrictions"] = sorted(restricted)
            if writer.count < total:
                raise ValueError(f"ACLED API returned {writer.count} of {total} events")
            if writer.count == 0:
                raise ValueError("ACLED API returned no events")
            ok = True
        finally:
            writer.close(ok)
            part.unlink(missing_ok=True)

    @staticmethod
    def _envelope(body, n: int):
        if not isinstance(body, dict):
            raise ValueError(f"ACLED API page {n}: unexpected response")
        if body.get("status") != 200 or body.get("success") is not True:
            raise ValueError(f"ACLED API page {n}: status {body.get('status')!r}, not a success")
        data = body.get("data")
        if not isinstance(data, list):
            raise ValueError(f"ACLED API page {n}: no data list (format change?)")
        if "next_cursor" not in body:
            raise ValueError(f"ACLED API page {n}: no next_cursor (format change?)")
        nxt = body["next_cursor"]
        if nxt is not None and (isinstance(nxt, bool) or not str(nxt).strip().isdigit()
                                or int(str(nxt)) <= 0):
            raise ValueError(f"ACLED API page {n}: unexpected next_cursor")
        count = body.get("count")
        if isinstance(count, int) and not isinstance(count, bool) and count != len(data):
            raise ValueError(f"ACLED API page {n}: count {count} but {len(data)} rows")
        # with_total=true is requested: total_count is the number of events matching the
        # query (the docs: count is the rows of this page, so it is no total).
        if body.get("total_count") is None:
            raise ValueError(f"ACLED API page {n}: no total (format change?)")
        return data, nxt, as_count(body["total_count"], "ACLED total_count")

    def parse(self, raw: Path) -> ParseResult:
        header, rows = aggregate_raw(raw, self.slug, DATASET, _type_code)
        if not rows:
            raise ValueError("ACLED raw file holds no events")
        indicators = _indicators()
        known = {m.code for m in indicators}
        extra = sorted({r.indicator for r in rows} - known)
        indicators += [IndicatorMeta(code, f"{code.replace('_', ' ').capitalize()} (ACLED)",
                                     "deaths" if code.startswith("fatalities") else "events")
                       for code in extra]
        warnings = []
        restricted = header["extra"].get("restrictions")
        if isinstance(restricted, list) and restricted:
            # Not "incomplete:": this is all the data the account may see.
            warnings.append("ACLED restricts this account's data ("
                            + ", ".join(str(x) for x in restricted)[:200] + ")")
        return ParseResult(rows=rows, complete=True, indicators=indicators,
                           vintage=f"accessed {header.get('accessed')}", warnings=warnings)
