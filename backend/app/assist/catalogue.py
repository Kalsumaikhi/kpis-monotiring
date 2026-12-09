"""Catalogue lookups for the Claude KPI assistant (spec "Settled points" 4).

- Series-list sources (connectors with DEFAULT_SERIES: FRED, OECD, UNCTAD, WHO GHO, UIS,
  OWID) propose a series id; ``check_series`` confirms it with the connector's ``check``
  (a metadata or one-series endpoint, never a full dataset).
- Whole-dataset sources (WDI, IMF, SIPRI, ...) propose "already tracked": ``find_covered``
  looks in the ``indicators`` table, and ``search_catalogue`` adds the source's own catalogue
  search where the connector has one (WDI, IMF), for a source that has never run.

The connector contract for ``search`` and ``check`` is in app/connectors/search.py. Errors
carry the exception type and HTTP status only, never a URL, exception text or key. A
source's own key is sent only to that source's host, by its connector, as scheduled runs do.
"""

from __future__ import annotations

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import credentials as creds
from app.connectors import curated
from app.connectors.base import KeyRejected
from app.connectors.registry import CONNECTORS
from app.connectors.search import MAX_RESULTS, NeedsKey, words
from app.models import Indicator, Source

__all__ = ["NeedsKey", "SERIES_SOURCES", "list_sources", "search_catalogue", "check_series",
           "find_covered"]

SERIES_SOURCES: frozenset[str] = frozenset(
    slug for slug, c in CONNECTORS.items() if curated.supports_series(c))


def _error(e: Exception) -> str:
    """'<Type> (HTTP n)', or just the type: never str(e), which can hold a URL and key."""
    if isinstance(e, KeyRejected):
        return f"key rejected (HTTP {e.status})"
    if isinstance(e, httpx.HTTPStatusError):
        return f"{type(e).__name__} (HTTP {e.response.status_code})"
    return type(e).__name__


def _source_row(session: Session, slug: str) -> Source | None:
    return session.scalar(select(Source).where(Source.slug == slug))


def _key(session: Session, slug: str) -> str | None:
    """The decrypted key of the source's own credential, if one is set and readable."""
    src = _source_row(session, slug)
    if src is None or src.credential_id is None:
        return None
    try:
        return creds.load(session, src.credential_id).secret or None
    except (KeyError, creds.KeyUnavailable):
        return None


def list_sources(session: Session) -> dict:
    """{"builtin": [{slug, name, area, supports_series, requires_key, requires_licence,
    key_set, enabled}], "custom": [names of the other sources]}."""
    rows = {s.slug: s for s in session.scalars(select(Source))}
    builtin = []
    for slug, c in CONNECTORS.items():
        row = rows.get(slug)
        requires_key = bool(getattr(c, "requires_key", False))
        requires_licence = bool(getattr(c, "requires_licence", False))
        builtin.append({
            "slug": slug, "name": c.name, "area": c.area,
            "supports_series": curated.supports_series(c),
            "requires_key": requires_key, "requires_licence": requires_licence,
            "key_set": bool(row is not None and row.credential_id is not None),
            # a row not created yet starts as sync_sources would create it
            "enabled": row.enabled if row is not None
            else not (requires_key or requires_licence),
        })
    custom = sorted(r.name for slug, r in rows.items() if slug not in CONNECTORS)
    return {"builtin": builtin, "custom": custom}


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def find_covered(session: Session, slug: str, query: str) -> list[dict]:
    """Indicators already stored for the source whose code and name, taken together, contain
    every query word (case-insensitive), up to 20: [{code, name, unit}]."""
    ws = words(query)
    if not ws:
        return []
    hay = Indicator.code + " " + func.coalesce(Indicator.name, "")
    stmt = (select(Indicator.code, Indicator.name, Indicator.unit)
            .join(Source, Source.id == Indicator.source_id)
            .where(Source.slug == slug, *(hay.ilike(_like(w), escape="\\") for w in ws))
            .order_by(Indicator.code).limit(MAX_RESULTS))
    return [{"code": c, "name": n, "unit": u} for c, n, u in session.execute(stmt)]


def search_catalogue(session: Session, client: httpx.Client, slug: str, query: str) -> dict:
    """{"matches": [connector search results], "tracked": [find_covered]}, or {"error": ...}."""
    connector = CONNECTORS.get(slug)
    if connector is None:
        return {"error": "unknown source"}
    if not words(query):
        return {"error": "empty query"}
    tracked = find_covered(session, slug, query)
    search = getattr(connector, "search", None)
    if search is None:
        return {"matches": [], "tracked": tracked}
    try:
        matches = search(client, query, key=_key(session, slug))
    except NeedsKey:
        return {"error": "needs key to search"}
    except (httpx.HTTPError, KeyRejected, ValueError, AttributeError, TypeError,
            KeyError) as e:
        return {"error": _error(e)}
    return {"matches": matches[:MAX_RESULTS], "tracked": tracked}


def _failed(error: str) -> dict:
    return {"ok": False, "name": None, "latest_period": None, "latest_value": None,
            "fetched": False, "error": error}


def check_series(session: Session, client: httpx.Client, slug: str, series_id: str) -> dict:
    """Validate one series id as the series editor would, then run the connector's check.
    Returns {"ok", "name", "latest_period", "latest_value", "fetched", "error"}."""
    connector = CONNECTORS.get(slug)
    if connector is None:
        return _failed("unknown source")
    try:
        (series_id,) = curated.validate_series([series_id])
    except ValueError as e:
        return _failed(str(e))  # names the id (at most 40 characters), never a URL
    if any(ch.isspace() for ch in series_id):
        # the editor allows inner spaces, but no built-in catalogue uses them
        return _failed("series id must not contain spaces")
    check = getattr(connector, "check", None)
    if check is None:
        return _failed("no check available")
    try:
        return check(client, series_id, key=_key(session, slug))
    except NeedsKey:
        return _failed("needs key to check")
    except (httpx.HTTPError, KeyRejected, ValueError, AttributeError, TypeError,
            KeyError) as e:
        return _failed(_error(e))
