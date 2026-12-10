"""Per-row matcher for the Claude KPI assistant (spec "How it works" 3).

For one assist row, Claude runs a short tool loop over the app's own tools (list_sources,
search_catalogue, check_series, test_link) plus, when enabled, Anthropic's web search server
tool, and ends by calling the strict `propose` tool. The app then re-runs the matching check
itself (`verify`) and never trusts the model's account of a test.

The loop follows the Messages API rules: every assistant `content` is passed back unchanged
(thinking and server-tool blocks included), all tool_results of one turn go back in a single
user message, and `pause_turn` is resumed by re-sending (each resume counts toward
MAX_TOOL_CALLS). Everything sent to Anthropic passes the outbound scrubber, built once per
row so keys saved during a batch are covered; tool results are trimmed.

match_row never raises for row-level problems: the row ends `error` with a clean reason. The
one exception is a rejected Claude key, which marks the key and raises KeyRejected so the
batch stops.
"""

from __future__ import annotations

import json
import logging
import re
from decimal import Decimal

import anthropic
import httpx
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import credentials as creds
from app.assist import catalogue, prompts
from app.assist.client import cap_left, get_settings_row, record_usage
from app.assist.redact import EXCERPT_LIMIT, Scrubber, build_scrubber
from app.connectors.registry import CONNECTORS
from app.connectors.search import words
from app.connectors.watch.testing import run_link_test
from app.models import AssistantSettings, AssistBatch, AssistRow, Source

log = logging.getLogger(__name__)

MAX_TOOL_CALLS = 12  # client tool calls + web searches + pause_turn resumes, per row
MAX_TOKENS = 16000
ROW_MAX_USD = 2.00  # one row's spend; at or above it Claude must propose on its next turn
BETAS = ["server-side-fallback-2026-07-01"]
WEB_SEARCH_TOOL = {"type": "web_search_20260318", "name": "web_search", "max_uses": 3}
NOTES_MAX = 600
MAX_ALTERNATIVES = 2
TOOL_RESULT_LIMIT = 6000  # JSON tool results; link excerpts use EXCERPT_LIMIT (2000)
CACHE = {"type": "ephemeral"}
TOOL_LIMIT_MSG = "tool-call limit reached"
# Set in the per-batch cache once the API refuses the web search tool, so later rows of
# the batch run without it (spec settled point 1).
WEB_SEARCH_OFF = "web_search_unavailable"
# Set in the per-batch cache once Claude has answered any request of the batch: the key
# works, so run_batch records its use (credentials.mark_used) when the batch ends.
ANSWERED = "answered"

KINDS = ("builtin", "covered", "custom", "none")
PAGE_KINDS = ("auto", "page", "api")
CONFIDENCE = ("high", "medium", "low")


class KeyRejected(Exception):
    """Anthropic answered 401 for the Claude key; the batch must stop. `cost` is what the
    row spent before the 401 (USD)."""

    def __init__(self, cost: float = 0.0):
        super().__init__("Claude key rejected")
        self.cost = cost


# --- tool definitions -------------------------------------------------------------

def _nullable(type_: str, description: str) -> dict:
    return {"anyOf": [{"type": type_}, {"type": "null"}], "description": description}


def _obj(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


_PROPOSAL_FIELDS = {
    "kind": {"type": "string", "enum": list(KINDS),
             "description": "builtin: a series id for a series-list source. covered: a "
                            "whole-dataset source already carries it. custom: a link to "
                            "watch. none: no reliable way found."},
    "source_slug": _nullable("string", "Built-in source slug (builtin, covered)."),
    "series_id": _nullable("string", "Exact series id (builtin)."),
    "indicator": _nullable("string", "Indicator code or name (covered)."),
    "url": _nullable("string", "Link to watch (custom)."),
    "page_kind": {"type": "string", "enum": list(PAGE_KINDS),
                  "description": "page for a web page, api for a JSON API, auto to detect."},
    "selector": _nullable("string", "Optional CSS selector for a page (custom)."),
    "kpi_name": {"type": "string", "description": "KPI name to use in the app."},
    "confidence": {"type": "string", "enum": list(CONFIDENCE)},
    "needs_key": {"type": "boolean", "description": "The source needs the owner's API key."},
    "needs_licence": {"type": "boolean",
                      "description": "The source needs a licence or sign-up."},
    "notes": {"type": "string",
              "description": f"Plain-language notes for the owner, at most {NOTES_MAX} "
                             "characters."},
}

PROPOSE_TOOL = {
    "name": "propose",
    "description": "Record the final answer for this KPI. Always call this exactly once to "
                   "finish, also when nothing was found (kind none). The app re-tests it.",
    "strict": True,
    "input_schema": _obj({
        **_PROPOSAL_FIELDS,
        "alternatives": {"type": "array", "items": _obj(_PROPOSAL_FIELDS),
                         "description": f"At most {MAX_ALTERNATIVES} real alternatives."},
    }),
}

APP_TOOLS = [
    {"name": "list_sources",
     "description": "List the app's built-in sources (slug, name, area, supports_series, "
                    "requires_key, requires_licence, key_set, enabled) and the names of "
                    "existing custom sources.",
     "strict": True, "input_schema": _obj({})},
    {"name": "search_catalogue",
     "description": "Search one built-in source's indicator catalogue. Returns up to 20 "
                    "matches (id, name, unit, coverage) and the indicators the app already "
                    "tracks for that source that match every query word.",
     "strict": True, "input_schema": _obj({
         "source_slug": {"type": "string"},
         "query": {"type": "string", "description": "A few words; all must match."}})},
    {"name": "check_series",
     "description": "Validate a series id for a series-list source and fetch its name and "
                    "latest value where cheap.",
     "strict": True, "input_schema": _obj({
         "source_slug": {"type": "string"}, "series_id": {"type": "string"}})},
    {"name": "test_link",
     "description": "Fetch a link once with the app's safety rules (robots.txt, no internal "
                    "addresses) and return the status, detected mode and an excerpt.",
     "strict": True, "input_schema": _obj({
         "url": {"type": "string"},
         "kind": {"type": "string", "enum": list(PAGE_KINDS)},
         "selector": _nullable("string", "Optional CSS selector.")})},
]


def tools(web_search: bool) -> list[dict]:
    return [*APP_TOOLS, PROPOSE_TOOL, *([WEB_SEARCH_TOOL] if web_search else [])]


# --- helpers ----------------------------------------------------------------------

def _str(v, limit: int | None = None) -> str | None:
    if not isinstance(v, str) or not v.strip():
        return None
    v = v.strip()
    return v[:limit] if limit else v


def _clean(inp, nested: bool = False) -> dict:
    """The propose input reduced to the schema's fields, types and limits."""
    inp = inp if isinstance(inp, dict) else {}
    kind = inp.get("kind") if inp.get("kind") in KINDS else "none"
    out = {
        "kind": kind,
        "source_slug": _str(inp.get("source_slug"), 100),
        "series_id": _str(inp.get("series_id"), 200),
        "indicator": _str(inp.get("indicator"), 200),
        "url": _str(inp.get("url"), 2048),
        "page_kind": inp.get("page_kind") if inp.get("page_kind") in PAGE_KINDS else "auto",
        "selector": _str(inp.get("selector"), 500),
        "kpi_name": _str(inp.get("kpi_name"), 200) or "",
        "confidence": inp.get("confidence") if inp.get("confidence") in CONFIDENCE else "low",
        "needs_key": inp.get("needs_key") is True,
        "needs_licence": inp.get("needs_licence") is True,
        "notes": (_str(inp.get("notes")) or "")[:NOTES_MAX],
    }
    if not nested:
        alts = inp.get("alternatives") if isinstance(inp.get("alternatives"), list) else []
        out["alternatives"] = [_clean(a, nested=True) for a in alts[:MAX_ALTERNATIVES]
                               if isinstance(a, dict)]
    return out


UNTRIMMED = frozenset({"url"})  # links are up to 2048 characters (url_problem)


def _scrub_obj(obj, scrubber: Scrubber):
    """Every string in a JSON-like value scrubbed and trimmed to EXCERPT_LIMIT, except the
    values of `url` keys, which are scrubbed but kept whole."""
    if isinstance(obj, str):
        return scrubber(obj, EXCERPT_LIMIT)
    if isinstance(obj, list):
        return [_scrub_obj(v, scrubber) for v in obj]
    if isinstance(obj, dict):
        return {k: scrubber(v) if k in UNTRIMMED and isinstance(v, str)
                else _scrub_obj(v, scrubber) for k, v in obj.items()}
    return obj


def _source_info(session: Session, slug: str) -> dict:
    c = CONNECTORS[slug]
    src = session.scalar(select(Source).where(Source.slug == slug))
    requires_key = bool(getattr(c, "requires_key", False))
    requires_licence = bool(getattr(c, "requires_licence", False))
    return {
        "source_name": c.name,
        "requires_key": requires_key, "requires_licence": requires_licence,
        "key_set": bool(src is not None and src.credential_id is not None),
        # a row not created yet starts as sync_sources would create it
        "source_enabled": src.enabled if src is not None
        else not (requires_key or requires_licence),
    }


def _cached(cache: dict | None, key: tuple, compute):
    if cache is None:
        return compute()
    if key not in cache:
        cache[key] = compute()
    return cache[key]


def _search(session, http, cache, slug: str, query: str) -> dict:
    key = ("search", slug, " ".join(words(query)))
    return _cached(cache, key,
                   lambda: catalogue.search_catalogue(session, http, slug, query))


def _check(session, http, cache, slug: str, series_id: str) -> dict:
    return _cached(cache, ("check", slug, series_id),
                   lambda: catalogue.check_series(session, http, slug, series_id))


# --- verification -----------------------------------------------------------------

def verify(session: Session, proposal: dict, http: httpx.Client | None = None,
           cache: dict | None = None, scrubber: Scrubber | None = None) -> tuple[str, dict]:
    """Re-check a proposal in the app. Returns (status, test): status is ready, attention,
    covered or not_found; test holds the check result (strings scrubbed and trimmed) and
    `attention`, the reasons a passing check was downgraded."""
    p = _clean(proposal)
    own = http is None
    http = http or httpx.Client()
    try:
        status, test, info = _verify(session, p, http, cache)
    finally:
        if own:
            http.close()
    reasons: list[str] = []
    if status == "ready":
        needs_key = p["needs_key"] or info.get("requires_key", False)
        needs_licence = p["needs_licence"] or info.get("requires_licence", False)
        if needs_key and not info.get("key_set", False):
            reasons.append("needs key")
        if needs_licence and not info.get("source_enabled", False):
            reasons.append("needs licence")
        if p["confidence"] == "low":
            reasons.append("low confidence")
        if reasons:
            status = "attention"
    test = {"kind": p["kind"], **test, **info, "attention": reasons}
    scrubber = scrubber or build_scrubber(session)
    return status, _scrub_obj(test, scrubber)


def _verify(session: Session, p: dict, http: httpx.Client, cache) -> tuple[str, dict, dict]:
    kind = p["kind"]
    if kind == "none":
        return "not_found", {}, {}
    if kind == "custom":
        if not p["url"]:
            return "attention", {"status": "error", "error": "no link given"}, {}
        res = run_link_test(session, p["url"], p["page_kind"], p["selector"])
        return ("ready" if res.get("status") == "ok" else "attention"), res, {}
    slug = p["source_slug"]
    if slug not in CONNECTORS:
        return "attention", {"ok": False, "error": "unknown source"}, {}
    info = _source_info(session, slug)
    if kind == "builtin":
        if not p["series_id"]:
            return "attention", {"ok": False, "error": "no series id given"}, info
        res = _check(session, http, cache, slug, p["series_id"])
        return ("ready" if res.get("ok") else "attention"), dict(res), info
    # covered: the indicators table, else the source's own catalogue (never run yet)
    if not p["indicator"]:
        return "attention", {"covered": [], "error": "no indicator given"}, info
    hits = catalogue.find_covered(session, slug, p["indicator"])
    test: dict = {"covered": hits}
    if not hits and getattr(CONNECTORS[slug], "search", None) is not None:
        res = _search(session, http, cache, slug, p["indicator"])
        want = p["indicator"].lower()
        hits = [{"code": m["id"], "name": m.get("name"), "unit": m.get("unit")}
                for m in res.get("matches") or []
                if want in (str(m.get("id", "")).lower(), str(m.get("name", "")).lower())]
        test = {"covered": hits, "in_catalogue_only": bool(hits)}
    return ("covered" if hits else "attention"), test, info


# --- tool execution ---------------------------------------------------------------

def _dump(obj, scrubber: Scrubber, limit: int = TOOL_RESULT_LIMIT) -> str:
    return scrubber(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str),
                    limit)


def _link_text(res: dict, scrubber: Scrubber) -> str:
    """A test_link result as plain text, scrubbed, at most EXCERPT_LIMIT characters."""
    lines = [f"status: {res.get('status')}", f"kind: {res.get('kind')}"]
    if res.get("error"):
        lines.append(f"error: {res['error']}")
    if res.get("json_preview"):
        lines.append("json values (path = value):")
        lines += [f"{e.get('path')} = {e.get('value')}" for e in res["json_preview"]]
    if res.get("text_preview"):
        lines += ["excerpt:", res["text_preview"]]
    return scrubber("\n".join(lines), EXCERPT_LIMIT)


class _BadInput(Exception):
    pass


def _arg(inp: dict, name: str) -> str:
    v = _str(inp.get(name)) if isinstance(inp, dict) else None
    if v is None:
        raise _BadInput(f"invalid input: {name} is required")
    return v


def _run_tool(session: Session, http: httpx.Client, cache: dict, scrubber: Scrubber,
              name: str, inp) -> tuple[str, bool]:
    """Run one client tool; returns (content, is_error). Never raises."""
    try:
        if name == "list_sources":
            return _dump(catalogue.list_sources(session), scrubber), False
        if name == "search_catalogue":
            res = _search(session, http, cache, _arg(inp, "source_slug"), _arg(inp, "query"))
            return _dump(res, scrubber), "error" in res
        if name == "check_series":
            res = _check(session, http, cache, _arg(inp, "source_slug"), _arg(inp, "series_id"))
            return _dump(res, scrubber), False
        if name == "test_link":
            kind = inp.get("kind") if inp.get("kind") in PAGE_KINDS else "auto"
            res = run_link_test(session, _arg(inp, "url"), kind, _str(inp.get("selector")))
            return _link_text(res, scrubber), False
        return f"unknown tool: {scrubber(str(name), 100)}", True
    except _BadInput as e:
        return str(e), True
    except Exception as e:  # noqa: BLE001 - a tool failure is reported to Claude, not raised
        session.rollback()
        log.warning("assist tool %s failed: %s", name, type(e).__name__)
        return f"tool failed: {type(e).__name__}", True


# --- the loop ---------------------------------------------------------------------

def _tokens(u) -> tuple[int, int, int]:
    def n(obj, attr):
        return int(getattr(obj, attr, None) or 0)
    inp = n(u, "input_tokens") + n(u, "cache_creation_input_tokens") + n(u, "cache_read_input_tokens")
    return inp, n(u, "output_tokens"), n(getattr(u, "server_tool_use", None), "web_search_requests")


def _record(session: Session, batch_id: int, model: str, resp) -> tuple[float, float, float | None]:
    """Ledger row plus the batch counters (an atomic UPDATE: rows may run in parallel).
    Returns (this response's cost, the batch's cost so far, the batch budget or None)."""
    u = getattr(resp, "usage", None)
    c = record_usage(session, "batch", getattr(resp, "model", None) or model, u) if u else 0.0
    i, o, s = _tokens(u) if u else (0, 0, 0)
    totals = session.execute(
        update(AssistBatch).where(AssistBatch.id == batch_id).values(
            input_tokens=AssistBatch.input_tokens + i,
            output_tokens=AssistBatch.output_tokens + o,
            search_requests=AssistBatch.search_requests + s,
            cost_usd=AssistBatch.cost_usd + Decimal(str(round(c, 6))))
        .returning(AssistBatch.cost_usd, AssistBatch.budget_usd)).first()
    session.commit()
    if totals is None:
        return c, 0.0, None
    return c, float(totals[0]), None if totals[1] is None else float(totals[1])


def _searches(resp) -> int:
    stu = getattr(getattr(resp, "usage", None), "server_tool_use", None)
    try:
        return int(getattr(stu, "web_search_requests", None) or 0)
    except (TypeError, ValueError):
        return 0


_WEB_SEARCH = re.compile(r"web[ _]search", re.IGNORECASE)


def _web_search_refused(e: anthropic.BadRequestError) -> bool:
    """A 400 invalid_request_error whose message names web search (the tool is not
    available to this organisation)."""
    body = e.body if isinstance(e.body, dict) else {}
    err = body.get("error") if isinstance(body.get("error"), dict) else body
    return (e.status_code == 400 and err.get("type") == "invalid_request_error"
            and bool(_WEB_SEARCH.search(str(err.get("message") or ""))))


def _web_search_flag(session: Session, unavailable: bool) -> None:
    """Store (or clear) assistant_settings.web_search_unavailable_at, shown on the Claude
    card. Only an actual change is written; best effort (never fails the row)."""
    try:
        cond = (AssistantSettings.web_search_unavailable_at.is_(None) if unavailable
                else AssistantSettings.web_search_unavailable_at.is_not(None))
        session.execute(update(AssistantSettings).where(AssistantSettings.id == 1, cond)
                        .values(web_search_unavailable_at=func.now() if unavailable else None))
        session.commit()
    except Exception as e:  # noqa: BLE001
        session.rollback()
        log.warning("could not store the web search state: %s", type(e).__name__)


def _set_error(session: Session, row_id: int, error: str) -> None:
    try:
        session.rollback()
        row = session.get(AssistRow, row_id)
        if row is not None:
            row.status, row.error = "error", error
            session.commit()
    except Exception as e:  # noqa: BLE001 - match_row never raises for a row
        log.warning("assist row %s: could not store error: %s", row_id, type(e).__name__)


def match_row(session_factory, row_id: int, client, cache: dict | None = None,
              http: httpx.Client | None = None) -> float:
    """Run one assist row through Claude and the app's checks; returns the row's cost (USD).

    `cache` is a per-batch dict (Task 4 passes one shared by the batch's rows): catalogue
    searches and series checks are cached by (slug, normalised query or id), and a refused
    web search tool is remembered. Raises KeyRejected only for a rejected Claude key."""
    cache = {} if cache is None else cache
    spent = [0.0]
    cred_id = None
    with session_factory() as session:
        http_client = None
        try:
            row = session.get(AssistRow, row_id)
            if row is None:
                return 0.0
            row.status, row.error = "checking", None
            row.proposal = row.test = row.advice = row.confidence = None
            settings = get_settings_row(session)
            model, cred_id = settings.model, settings.credential_id
            web = bool(settings.web_search) and not cache.get(WEB_SEARCH_OFF)
            batch_id = row.batch_id
            user = prompts.user_message(row.kpi_name, row.source_name, row.notes)
            session.commit()
            scrubber = build_scrubber(session)  # per row: covers keys saved mid-batch
            first = {"role": "user", "content": scrubber(user)}
            session.commit()
            http_client = http or httpx.Client()
            result = _loop(session, client, http_client, cache, scrubber, model, web,
                           batch_id, first, spent)
            if isinstance(result, str):
                _set_error(session, row_id, result)
                return spent[0]
            # what is tested is exactly what is stored (and what Add selected will add)
            stored = _scrub_obj(result, scrubber)
            status, test = verify(session, stored, http_client, cache, scrubber)
            row = session.get(AssistRow, row_id)
            row.status, row.test, row.proposal = status, test, stored
            row.advice, row.confidence = stored["notes"] or None, stored["confidence"]
            session.commit()
            return spent[0]
        except anthropic.AuthenticationError:
            _set_error(session, row_id, "Claude key rejected")
            if cred_id is not None:
                creds.mark_used(session, cred_id, "key rejected")
            raise KeyRejected(spent[0]) from None
        except Exception as e:  # noqa: BLE001 - row-level: never raise
            log.warning("assist row %s failed: %s", row_id, type(e).__name__)
            _set_error(session, row_id, f"unexpected error: {type(e).__name__}")
            return spent[0]
        finally:
            if http is None and http_client is not None:
                http_client.close()


def _create(client, model, web, messages, container):
    # Caching: an explicit breakpoint after the fixed tools + system prompt, plus top-level
    # automatic caching for the growing history (the turns re-sent on every request).
    kw = {"model": model, "max_tokens": MAX_TOKENS, "thinking": {"type": "adaptive"},
          "betas": BETAS, "fallbacks": "default",
          "system": [{"type": "text", "text": prompts.SYSTEM, "cache_control": CACHE}],
          "cache_control": CACHE, "tools": tools(web), "tool_choice": {"type": "auto"},
          "messages": messages}
    if container:
        kw["container"] = container
    return client.beta.messages.create(**kw)


def _over_budget(session: Session, row_spent: float, batch_cost: float,
                 budget: float | None) -> bool:
    if row_spent >= ROW_MAX_USD or (budget is not None and batch_cost >= budget):
        return True
    left = cap_left(session)
    return left is not None and left <= 0


def _loop(session, client, http, cache, scrubber, model, web, batch_id, first,
          spent) -> dict | str:
    """The tool loop. Returns the cleaned propose input, or a row error string. Lets
    AuthenticationError through; other API errors become row errors.

    Limits: MAX_TOOL_CALLS (client tool calls, web searches and pause_turn resumes) and
    spend (ROW_MAX_USD, the batch budget, the monthly cap). When one is reached after a
    tool_use turn, Claude gets one more turn with CAP_REACHED and must propose in it."""
    messages: list[dict] = [first]
    calls = 0
    nudged: str | None = None  # the limit Claude was told about
    container = None
    while True:
        try:
            resp = _create(client, model, web, messages, container)
        except anthropic.AuthenticationError:
            raise
        except anthropic.BadRequestError as e:
            if web and len(messages) == 1 and _web_search_refused(e):
                log.warning("web search refused (%s, HTTP %s): %s; continuing without it",
                            type(e).__name__, e.status_code, scrubber(str(e.message), 300))
                cache[WEB_SEARCH_OFF] = True
                web = False
                _web_search_flag(session, True)
                continue
            return "Claude API error (BadRequestError, HTTP 400)"
        except (anthropic.RateLimitError, anthropic.OverloadedError,
                anthropic.APIConnectionError):
            return "Claude unavailable, try again"
        except anthropic.APIStatusError as e:
            return f"Claude API error ({type(e).__name__}, HTTP {e.status_code})"
        c, batch_cost, budget = _record(session, batch_id, model, resp)
        cache[ANSWERED] = True
        spent[0] += c
        searched = _searches(resp)
        calls += searched
        if web and searched:
            _web_search_flag(session, False)  # web search works for this key/org again
        if getattr(resp, "container", None) is not None:
            container = getattr(resp.container, "id", None) or container
        stop = resp.stop_reason
        if stop == "refusal":
            return "Claude declined this request"
        if stop == "max_tokens":
            return "no proposal (max_tokens)"
        uses = [b for b in resp.content if getattr(b, "type", None) == "tool_use"]
        prop = next((b for b in uses if b.name == "propose"), None)
        if prop is not None:
            return _clean(prop.input)
        over = _over_budget(session, spent[0], batch_cost, budget)
        if stop == "pause_turn":
            if nudged:
                return f"no proposal ({nudged})"
            if over:
                return "no proposal (budget reached)"
            calls += 1
            if calls > MAX_TOOL_CALLS:
                return "no proposal (tool-call cap reached)"
            messages.append({"role": "assistant", "content": resp.content})
            continue
        if stop != "tool_use" or not uses:
            return f"no proposal ({stop})"
        if nudged:
            return f"no proposal ({nudged})"
        messages.append({"role": "assistant", "content": resp.content})
        allowed = max(0, MAX_TOOL_CALLS - calls)
        results: list[dict] = []
        for n, b in enumerate(uses):
            if n < allowed:
                content, is_error = _run_tool(session, http, cache, scrubber, b.name, b.input)
            else:
                content, is_error = TOOL_LIMIT_MSG, True
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": content,
                            "is_error": is_error})
        session.commit()  # no transaction held open across the next API call
        calls += min(len(uses), allowed)
        if over:
            nudged = "budget reached"
        elif calls >= MAX_TOOL_CALLS:
            nudged = "tool-call cap reached"
        if nudged:
            results.append({"type": "text", "text": prompts.CAP_REACHED})
        messages.append({"role": "user", "content": results})
