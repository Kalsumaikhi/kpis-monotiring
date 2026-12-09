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
``quote(id, safe="")``. Bodies are streamed and capped at ``MAX_BODY`` (ResponseTooLarge).
``get_json`` checks the top-level JSON type (ValueError for HTML or the wrong type).
Whole-catalogue downloads go through ``cached`` (process-level, ``CATALOGUE_TTL``).
"""

from __future__ import annotations

import threading
import time
import unicodedata
from collections.abc import Callable
from typing import Any

import httpx

HEADERS = {"User-Agent": "KPI-Monitor/1.0"}
TIMEOUT = 20.0
MAX_RESULTS = 20
MAX_BODY = 5 << 20  # bytes per catalogue response (the largest seen: OECD stubs, 1.7 MB)
CATALOGUE_TTL = 600.0  # seconds a downloaded catalogue is reused
MAX_CACHE_ENTRIES = 64  # oldest evicted first (WDI keys carry the user's query)

clock: Callable[[], float] = time.monotonic  # tests replace it
_cache: dict[Any, tuple[float, Any]] = {}
_cache_lock = threading.Lock()


class NeedsKey(Exception):
    """The source's catalogue can't be read without the user's key."""


class ResponseTooLarge(ValueError):
    """A catalogue response was bigger than MAX_BODY."""


def cached(key, ttl: float, loader: Callable[[], Any]):
    """``loader()``'s value, reused for ``ttl`` seconds per ``key``. An exception from the
    loader propagates and nothing is stored, so a loader must validate what it returns
    (raise on a bad shape) before returning it. The lock is not held while loading, so two
    threads may both load once; the later value wins. Each call drops expired entries, and
    the cache holds at most MAX_CACHE_ENTRIES (the oldest stored are evicted first)."""
    with _cache_lock:
        now = clock()
        for k in [k for k, (expires, _) in _cache.items() if expires <= now]:
            del _cache[k]
        hit = _cache.get(key)
        if hit is not None:
            return hit[1]
    value = loader()
    with _cache_lock:
        _cache.pop(key, None)  # re-inserted last: dicts keep insertion order
        _cache[key] = (clock() + ttl, value)
        while len(_cache) > MAX_CACHE_ENTRIES:
            del _cache[next(iter(_cache))]
    return value


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def get(client: httpx.Client, url: str, *, params=None, headers=None,
        follow_redirects: bool = False) -> httpx.Response:
    """GET with the shared User-Agent and timeout; the body is read (decoded) up to
    MAX_BODY bytes, beyond which ResponseTooLarge is raised."""
    with client.stream("GET", url, params=params, headers={**HEADERS, **(headers or {})},
                       timeout=TIMEOUT, follow_redirects=follow_redirects) as resp:
        body = bytearray()
        for chunk in resp.iter_bytes():
            body += chunk
            if len(body) > MAX_BODY:
                raise ResponseTooLarge(f"response larger than {MAX_BODY >> 20} MB")
        # The body is already decoded: drop the headers that describe the wire encoding.
        kept = [(k, v) for k, v in resp.headers.multi_items()
                if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
        return httpx.Response(resp.status_code, headers=kept, content=bytes(body),
                              request=resp.request)


def json_body(resp: httpx.Response, expect: type = dict):
    """Raise for a non-2xx status; return the JSON body. ValueError when it is not JSON
    (an HTML page) or its top level is not ``expect`` (dict or list)."""
    resp.raise_for_status()
    body = resp.json()  # json.JSONDecodeError is a ValueError
    if not isinstance(body, expect):
        raise ValueError(f"expected a JSON {expect.__name__}, got {type(body).__name__}")
    return body


def get_json(client: httpx.Client, url: str, *, expect: type = dict, missing: tuple = (),
             **kw):
    """GET and ``json_body``; None when the status is in ``missing`` (e.g. 204, 404)."""
    resp = get(client, url, **kw)
    if resp.status_code in missing:
        return None
    return json_body(resp, expect)


def words(query: str) -> list[str]:
    """The lowercased words of a query; control characters (NUL included) split words."""
    text = "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in str(query))
    return [w for w in text.lower().split() if w]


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
