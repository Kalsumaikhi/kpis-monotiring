"""Shared helpers for the optional connector methods ``search`` and ``check`` (used by
app/assist/catalogue.py, Claude KPI assistant).

- ``search(client, query, key=None) -> list[dict]``: catalogue entries
  ``{"id", "name", "unit", "coverage"}``, at most ``MAX_RESULTS``.
- ``check(client, series_id, key=None) -> dict``: ``{"ok", "name", "latest_period",
  "latest_value", "fetched", "error"}`` from a metadata or one-series endpoint, never a full
  dataset. ``fetched`` False means the id was confirmed in the catalogue only. A definite
  "not there" is ``ok`` False with a short reason; an HTTP or transport failure raises (the
  caller reports the exception type and status only).

Every request sends ``HEADERS`` with ``TIMEOUT`` and passes ids via params or
``quote(id, safe="")``.
"""

from __future__ import annotations

import httpx

HEADERS = {"User-Agent": "KPI-Monitor/1.0"}
TIMEOUT = 20.0
MAX_RESULTS = 20


class NeedsKey(Exception):
    """The source's catalogue can't be read without the user's key."""


def get(client: httpx.Client, url: str, *, params=None, headers=None,
        follow_redirects: bool = False) -> httpx.Response:
    """GET with the shared User-Agent and timeout."""
    return client.get(url, params=params, headers={**HEADERS, **(headers or {})},
                      timeout=TIMEOUT, follow_redirects=follow_redirects)


def get_json(client: httpx.Client, url: str, **kw):
    """GET, raise for a non-2xx status, return the JSON body (ValueError if it is not JSON)."""
    resp = get(client, url, **kw)
    resp.raise_for_status()
    return resp.json()


def words(query: str) -> list[str]:
    """The lowercased words of a query."""
    return [w for w in str(query).lower().split() if w]


def matches(ws: list[str], *texts) -> bool:
    """Every word occurs (case-insensitively) in the texts taken together."""
    hay = " ".join(str(t) for t in texts if t).lower()
    return bool(ws) and all(w in hay for w in ws)


def entry(id: str, name: str | None, unit: str | None = None,
          coverage: str | None = None) -> dict:
    return {"id": str(id), "name": str(name or id), "unit": unit or None,
            "coverage": coverage or None}


def checked(name: str | None, latest_period=None, latest_value=None, fetched: bool = True) -> dict:
    return {"ok": True, "name": name or None,
            "latest_period": None if latest_period is None else str(latest_period),
            "latest_value": None if latest_value is None else str(latest_value),
            "fetched": fetched, "error": None}


def not_found(error: str, name: str | None = None) -> dict:
    return {"ok": False, "name": name, "latest_period": None, "latest_value": None,
            "fetched": False, "error": error}
