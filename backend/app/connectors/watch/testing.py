"""One-off link test: fetch and extract a URL once, writing nothing.

Shared by the Test link route (routes_watch.test_link) and the Claude assistant
(app/assist/matcher.py). The fetch goes through the watch fetcher unchanged, so robots.txt,
the per-host throttle, the internal-address block and the per-hop redirect checks all apply.
The assistant calls it with no credential and no browser.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from app import credentials as creds
from app import logins
from app.connectors.watch.connector import _process
from app.connectors.watch.extract import flatten_json
from app.connectors.watch.fetch import FetchState, fetch_target, preflight

KINDS = ("auto", "page", "api")
PREVIEW_CHARS = 2000
PREVIEW_PATHS = 50


def url_problem(url) -> str | None:
    """None for an http(s) link of at most 2048 characters, else the reason."""
    v = (url or "").strip() if isinstance(url, str) else ""
    parts = urlsplit(v)
    if parts.scheme not in ("http", "https") or not parts.hostname or len(v) > 2048:
        return "url must be an http(s) link"
    return None


def run_link_test(session: Session | None, url: str, kind: str = "auto",
                  selector: str | None = None, *, use_browser: bool = False,
                  credential: creds.Credential | None = None, state=None) -> dict:
    """Fetch and extract once. Returns {"status", "kind"} plus "error" when the status is not
    ok, else "json_preview" (up to 50 {path, value}) or "text_preview" (up to 2000 chars).

    `credential`, `state` (a saved login session) and `use_browser` are for the Test link
    route, which checks them first; the assistant passes none of them. `session` is unused
    today and kept for callers that hold one (no transaction is needed during the fetch)."""
    if kind not in KINDS:
        kind = "auto"
    problem = url_problem(url)
    if problem:
        return {"status": "error", "kind": kind, "error": problem}
    url = url.strip()
    entry = {"id": 0, "kpi_name": "", "url": url, "kind": kind, "selector": selector or None}
    with httpx.Client(timeout=30) as client:
        try:
            if credential is not None and credential.kind == "login":
                res = preflight(client, FetchState(), url)
                if res is None:
                    res, _, _ = logins.browser_fetch(url, credential, state, kind)
            else:
                res = fetch_target(client, url, use_browser, credential=credential)
            e = _process(entry, res, credential)
            if e.get("error"):
                e["error"] = creds.redact(e["error"], credential)
        except Exception as exc:  # noqa: BLE001 - report, never raise
            return {"status": "error", "kind": kind,
                    "error": f"unexpected error: {type(exc).__name__}"}
    out: dict = {"status": e["status"], "kind": e.get("kind", kind)}
    if e["status"] != "ok":
        out["error"] = e.get("error")
    elif "json" in e:
        out["json_preview"] = [{"path": p, "value": v}
                               for p, v in list(flatten_json(e["json"]).items())[:PREVIEW_PATHS]]
    else:
        out["text_preview"] = e["text"][:PREVIEW_CHARS]
    return out
