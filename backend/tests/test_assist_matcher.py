"""Per-row Claude matcher (plan Task 3). Claude is a scripted fake; no network is touched."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import select

from app import credentials as creds
from app.assist import catalogue, matcher
from app.assist.client import cost, get_settings_row
from app.models import (
    AssistBatch,
    AssistRow,
    AssistUsage,
    Credential,
    Indicator,
    Source,
)

SECRET = "sk-ant-very-secret-value-123"
MODEL = "claude-opus-5-5"


# --- the fake SDK ---------------------------------------------------------------

def usage(i=1000, o=200, searches=0):
    stu = SimpleNamespace(web_search_requests=searches) if searches else None
    return SimpleNamespace(input_tokens=i, output_tokens=o, cache_creation_input_tokens=0,
                           cache_read_input_tokens=0, server_tool_use=stu)


def tool_use(name, inp, id=None):
    return SimpleNamespace(type="tool_use", id=id or f"tu_{name}", name=name, input=inp)


def text(t):
    return SimpleNamespace(type="text", text=t)


def thinking():
    return SimpleNamespace(type="thinking", thinking="", signature="sig")


def msg(*content, stop="tool_use", u=None):
    return SimpleNamespace(content=list(content), stop_reason=stop, usage=u or usage(),
                           model=MODEL, container=None, stop_details=None)


def proposal(**kw):
    base = {"kind": "none", "source_slug": None, "series_id": None, "indicator": None,
            "url": None, "page_kind": "auto", "selector": None, "kpi_name": "CPI",
            "confidence": "high", "needs_key": False, "needs_licence": False,
            "notes": "found it", "alternatives": []}
    base.update(kw)
    return base


def propose(**kw):
    return msg(thinking(), tool_use("propose", proposal(**kw)))


class FakeMessages:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def create(self, **kw):
        # messages is appended to after the call; keep the list as it was sent
        self.calls.append({**kw, "messages": list(kw["messages"])})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeClient:
    def __init__(self, script):
        self.messages = FakeMessages(script)
        self.beta = SimpleNamespace(messages=self.messages)


def api_error(cls, status):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("boom", response=httpx.Response(status, request=req), body=None)


# --- fixtures -------------------------------------------------------------------

@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())


@pytest.fixture
def claude_key(db_session):
    cred = Credential(name="Claude", kind="header", header_name="x-api-key",
                      secret_enc=creds.encrypt(SECRET))
    db_session.add(cred)
    db_session.flush()
    get_settings_row(db_session).credential_id = cred.id
    db_session.flush()
    return cred


@pytest.fixture
def row(db_session, claude_key):
    b = AssistBatch(status="running")
    db_session.add(b)
    db_session.flush()
    r = AssistRow(batch_id=b.id, position=0, kpi_name="Consumer prices", source_name="FRED",
                  notes="US, monthly")
    db_session.add(r)
    db_session.flush()
    return r


def keyed_source(db_session, slug, name):
    cred = Credential(name=f"{slug} key", kind="query", param_name="api_key",
                      secret_enc=creds.encrypt("fred-key-0123456789"))
    db_session.add(cred)
    db_session.flush()
    src = Source(slug=slug, name=name, area="economy", access="api", credential_id=cred.id)
    db_session.add(src)
    db_session.flush()
    return src


def ok_check(*a, **k):
    return {"ok": True, "name": "CPI for all urban consumers", "latest_period": "2026-10",
            "latest_value": "321.5", "fetched": True, "error": None}


def run(session_factory, db_session, row, script, cache=None):
    client = FakeClient(script)
    spent = matcher.match_row(session_factory, row.id, client, cache=cache)
    db_session.expire_all()
    return client, spent, db_session.get(AssistRow, row.id)


def tool_results(call):
    """The tool_result blocks of the last (user) message of a recorded call."""
    last = call["messages"][-1]
    assert last["role"] == "user"
    return [b for b in last["content"] if b["type"] == "tool_result"]


# --- tests ----------------------------------------------------------------------

def test_builtin_proposal_verified_ready(db_session, session_factory, row, monkeypatch):
    keyed_source(db_session, "fred", "FRED")
    searched = []

    def fake_search(session, client, slug, query):
        searched.append((slug, query))
        return {"matches": [{"id": "CPIAUCSL", "name": "CPI", "unit": None, "coverage": None}],
                "tracked": []}

    monkeypatch.setattr(catalogue, "search_catalogue", fake_search)
    monkeypatch.setattr(catalogue, "check_series", ok_check)
    client, spent, r = run(session_factory, db_session, row, [
        msg(thinking(), tool_use("search_catalogue", {"source_slug": "fred", "query": "cpi"})),
        propose(kind="builtin", source_slug="fred", series_id="CPIAUCSL"),
    ])
    assert searched == [("fred", "cpi")]
    assert r.status == "ready", r.test
    assert r.proposal["series_id"] == "CPIAUCSL" and r.confidence == "high"
    assert r.advice == "found it" and r.test["ok"] is True and r.error is None
    assert spent > 0
    # the search result went back to Claude as the tool_result for that call
    (res,) = tool_results(client.messages.calls[1])
    assert res["tool_use_id"] == "tu_search_catalogue" and "CPIAUCSL" in res["content"]


@respx.mock
def test_internal_url_proposal_is_not_ready(db_session, session_factory, row):
    _, _, r = run(session_factory, db_session, row, [
        propose(kind="custom", url="http://127.0.0.1/x", page_kind="page"),
    ])
    assert r.status == "attention"
    assert r.test["status"] != "ok" and r.test["error"] == "destination not allowed"


CAP_SCRIPT = [msg(tool_use("list_sources", {}, id=f"t{i}")) for i in range(13)]


@pytest.mark.parametrize("script, error", [
    ([msg(text("I could not find it."), stop="end_turn")], "no proposal (end_turn)"),
    ([msg(text("partial"), stop="max_tokens")], "no proposal (max_tokens)"),
    ([msg(stop="refusal")], "Claude declined this request"),
    (CAP_SCRIPT, "no proposal (tool-call cap reached)"),
], ids=["end_turn", "max_tokens", "refusal", "cap"])
def test_no_proposal_marks_row_error(db_session, session_factory, row, script, error):
    client, _, r = run(session_factory, db_session, row, list(script))
    assert r.status == "error" and r.error == error
    assert r.proposal is None
    assert len(client.messages.calls) <= matcher.MAX_TOOL_CALLS + 1
    if error.endswith("cap reached)"):
        nudge = client.messages.calls[-1]["messages"][-1]["content"][-1]
        assert nudge == {"type": "text", "text": matcher.prompts.CAP_REACHED}


def test_excerpt_is_trimmed_and_scrubbed(db_session, session_factory, row, monkeypatch):
    preview = "a" * 100 + f" key={SECRET} " + "b" * 5000
    calls = []

    def fake_link(session, url, kind="auto", selector=None, **kw):
        calls.append((url, kind, selector))
        return {"status": "ok", "kind": "page", "text_preview": preview}

    monkeypatch.setattr(matcher, "run_link_test", fake_link)
    link = {"url": "https://stats.example/cpi", "kind": "page", "selector": None}
    client, _, r = run(session_factory, db_session, row, [
        msg(tool_use("test_link", link)),
        propose(kind="custom", url="https://stats.example/cpi", page_kind="page"),
    ])
    (res,) = tool_results(client.messages.calls[1])
    assert len(res["content"]) <= 2000 and SECRET not in res["content"]
    assert calls[0] == ("https://stats.example/cpi", "page", None)
    # the stored test is scrubbed and trimmed as well
    assert r.status == "ready"
    assert SECRET not in json.dumps(r.test) and len(r.test["text_preview"]) <= 2000


def test_user_message_is_scrubbed(db_session, session_factory, row):
    row.notes = f"use key {SECRET}"
    db_session.flush()
    client, _, _ = run(session_factory, db_session, row, [propose(kind="none")])
    first = json.dumps(client.messages.calls[0]["messages"][0], default=str)
    assert SECRET not in first and "Consumer prices" in first


def test_needs_key_downgrades_to_attention(db_session, session_factory, row, monkeypatch):
    monkeypatch.setattr(catalogue, "check_series", ok_check)
    _, _, r = run(session_factory, db_session, row, [
        propose(kind="builtin", source_slug="oecd", series_id="OECD.SDD.X,DSD@DF,1.0/A..",
                needs_key=True),
    ])
    assert r.status == "attention" and r.test["ok"] is True
    assert "needs key" in r.test["attention"]


def test_low_confidence_downgrades_to_attention(db_session, session_factory, row, monkeypatch):
    keyed_source(db_session, "fred", "FRED")
    monkeypatch.setattr(catalogue, "check_series", ok_check)
    _, _, r = run(session_factory, db_session, row, [
        propose(kind="builtin", source_slug="fred", series_id="CPIAUCSL", confidence="low"),
    ])
    assert r.status == "attention" and r.confidence == "low"


def test_covered_for_whole_dataset_source(db_session, session_factory, row):
    src = Source(slug="sipri-milex", name="SIPRI Milex", area="security", access="url")
    db_session.add(src)
    db_session.flush()
    db_session.add(Indicator(source_id=src.id, code="milex_usd",
                             name="Military expenditure (current USD)"))
    db_session.flush()
    _, _, r = run(session_factory, db_session, row, [
        propose(kind="covered", source_slug="sipri-milex", indicator="military expenditure"),
    ])
    assert r.status == "covered"
    assert r.test["covered"][0]["code"] == "milex_usd"


def test_covered_without_hit_needs_attention(db_session, session_factory, row):
    _, _, r = run(session_factory, db_session, row, [
        propose(kind="covered", source_slug="sipri-milex", indicator="nothing like this"),
    ])
    assert r.status == "attention" and r.test["covered"] == []


def test_none_is_not_found(db_session, session_factory, row):
    _, _, r = run(session_factory, db_session, row, [propose(kind="none", notes="no source")])
    assert r.status == "not_found" and r.advice == "no source"


def test_auth_error_raises_key_rejected_and_marks_key(db_session, session_factory, row,
                                                       claude_key):
    client = FakeClient([api_error(anthropic.AuthenticationError, 401)])
    with pytest.raises(matcher.KeyRejected):
        matcher.match_row(session_factory, row.id, client)
    db_session.expire_all()
    r = db_session.get(AssistRow, row.id)
    assert r.status == "error" and r.error == "Claude key rejected"
    assert db_session.get(Credential, claude_key.id).last_error == "key rejected"


@pytest.mark.parametrize("exc", [
    api_error(anthropic.RateLimitError, 429),
    anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com")),
], ids=["rate_limit", "connection"])
def test_unavailable_marks_row_error(db_session, session_factory, row, exc):
    _, _, r = run(session_factory, db_session, row, [exc])
    assert r.status == "error" and r.error == "Claude unavailable, try again"


def test_other_api_error_reports_type_and_status_only(db_session, session_factory, row):
    _, _, r = run(session_factory, db_session, row,
                  [api_error(anthropic.InternalServerError, 500)])
    assert r.status == "error" and r.error == "Claude API error (InternalServerError, HTTP 500)"


def test_usage_recorded(db_session, session_factory, row, monkeypatch):
    monkeypatch.setattr(catalogue, "list_sources", lambda s: {"builtin": [], "custom": []})
    _, spent, r = run(session_factory, db_session, row, [
        msg(tool_use("list_sources", {}), u=usage(1000, 100, searches=2)),
        msg(tool_use("propose", proposal()), stop="tool_use", u=usage(3000, 300)),
    ])
    rows = db_session.scalars(select(AssistUsage)).all()
    assert len(rows) == 2 and {u.kind for u in rows} == {"batch"}
    expected = cost(MODEL, 1000, 100, 2) + cost(MODEL, 3000, 300)
    assert sum(float(u.cost_usd) for u in rows) == pytest.approx(expected)
    assert spent == pytest.approx(expected)
    b = db_session.get(AssistBatch, r.batch_id)
    assert float(b.cost_usd) == pytest.approx(expected)
    assert (b.input_tokens, b.output_tokens, b.search_requests) == (4000, 400, 2)


def test_request_shape(db_session, session_factory, row):
    client, _, _ = run(session_factory, db_session, row, [propose()])
    (call,) = client.messages.calls
    assert call["model"] == MODEL and call["max_tokens"] == matcher.MAX_TOKENS
    assert call["thinking"] == {"type": "adaptive"}
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["fallbacks"] == "default"
    assert call["tool_choice"] == {"type": "auto"}
    for banned in ("temperature", "budget_tokens", "top_p", "top_k"):
        assert banned not in call
    assert call["system"] == [{"type": "text", "text": matcher.prompts.SYSTEM,
                               "cache_control": {"type": "ephemeral"}}]
    assert call["cache_control"] == {"type": "ephemeral"}  # automatic, for the history
    tools = {t["name"]: t for t in call["tools"]}
    assert set(tools) == {"list_sources", "search_catalogue", "check_series", "test_link",
                          "propose", "web_search"}
    assert tools["web_search"] == {"type": "web_search_20260318", "name": "web_search",
                                   "max_uses": 3}
    p = tools["propose"]
    assert p["strict"] is True and p["input_schema"]["additionalProperties"] is False
    assert set(p["input_schema"]["required"]) == set(p["input_schema"]["properties"])
    # no prefill: the conversation starts and ends with the user
    assert [m["role"] for m in call["messages"]] == ["user"]


def test_web_search_off(db_session, session_factory, row):
    get_settings_row(db_session).web_search = False
    db_session.flush()
    client, _, _ = run(session_factory, db_session, row, [propose()])
    assert "web_search" not in {t["name"] for t in client.messages.calls[0]["tools"]}


def test_parallel_results_in_one_message_and_content_passed_back(
        db_session, session_factory, row, monkeypatch):
    monkeypatch.setattr(catalogue, "list_sources", lambda s: {"builtin": [], "custom": []})
    monkeypatch.setattr(catalogue, "search_catalogue",
                        lambda s, c, slug, q: {"matches": [], "tracked": []})
    first = msg(thinking(), text("Looking."),
                tool_use("list_sources", {}, id="a"),
                tool_use("search_catalogue", {"source_slug": "who-gho", "query": "x"}, id="b"))
    client, _, _ = run(session_factory, db_session, row, [first, propose()])
    second = client.messages.calls[1]["messages"]
    assert second[1] == {"role": "assistant", "content": first.content}
    assert second[1]["content"] is first.content  # unchanged, thinking included
    assert [r["tool_use_id"] for r in tool_results(client.messages.calls[1])] == ["a", "b"]
    assert len(second) == 3


def test_pause_turn_is_resent_unchanged(db_session, session_factory, row):
    server = SimpleNamespace(type="server_tool_use", id="srv1", name="web_search",
                             input={"query": "cpi"})
    paused = msg(thinking(), server, stop="pause_turn")
    client, _, r = run(session_factory, db_session, row, [paused, propose()])
    second = client.messages.calls[1]["messages"]
    assert len(second) == 2 and second[1] == {"role": "assistant", "content": paused.content}
    assert r.status == "not_found"


def test_unknown_tool_and_bad_input_are_errors_for_claude(db_session, session_factory, row):
    client, _, _ = run(session_factory, db_session, row, [
        msg(tool_use("delete_everything", {}, id="x"),
            tool_use("search_catalogue", {"source_slug": "fred"}, id="y")),
        propose(),
    ])
    a, b = tool_results(client.messages.calls[1])
    assert a["is_error"] is True and b["is_error"] is True


def test_search_catalogue_cached_per_batch(db_session, session_factory, row, monkeypatch):
    calls = []

    def fake_search(session, client, slug, query):
        calls.append(query)
        return {"matches": [], "tracked": []}

    monkeypatch.setattr(catalogue, "search_catalogue", fake_search)
    cache = {}
    run(session_factory, db_session, row, [
        msg(tool_use("search_catalogue", {"source_slug": "oecd", "query": "Consumer  Prices"})),
        msg(tool_use("search_catalogue", {"source_slug": "oecd", "query": "consumer prices"})),
        propose(),
    ], cache=cache)
    assert calls == ["Consumer  Prices"]


def test_scrubber_rebuilt_per_row(db_session, session_factory, row):
    """A key saved after an earlier row ran is still scrubbed from a later row."""
    cache = {}
    run(session_factory, db_session, row, [propose()], cache=cache)
    late = "late-added-secret-987654"
    db_session.add(Credential(name="Late", kind="header", header_name="X-K",
                              secret_enc=creds.encrypt(late)))
    r2 = AssistRow(batch_id=row.batch_id, position=1, kpi_name="GDP", source_name="X",
                   notes=f"try {late}")
    db_session.add(r2)
    db_session.flush()
    client = FakeClient([propose()])
    matcher.match_row(session_factory, r2.id, client, cache=cache)
    assert late not in json.dumps(client.messages.calls[0]["messages"], default=str)


def test_verify_custom_and_builtin_directly(db_session, monkeypatch):
    monkeypatch.setattr(catalogue, "check_series",
                        lambda *a, **k: {**ok_check(), "ok": False, "error": "unknown id"})
    status, test = matcher.verify(db_session, proposal(kind="builtin", source_slug="oecd",
                                                       series_id="NOPE"))
    assert status == "attention" and test["error"] == "unknown id"
    status, test = matcher.verify(db_session, proposal(kind="custom", url="ftp://x"))
    assert status == "attention" and test["error"]
    status, _ = matcher.verify(db_session, proposal(kind="builtin", source_slug="nope",
                                                    series_id="A"))
    assert status == "attention"


def test_missing_row_is_a_no_op(session_factory):
    assert matcher.match_row(session_factory, 10**12, FakeClient([])) == 0.0


def test_batch_cost_accumulates_numeric(db_session, session_factory, row):
    run(session_factory, db_session, row, [propose()])
    b = db_session.get(AssistBatch, row.batch_id)
    assert isinstance(b.cost_usd, Decimal) and b.cost_usd > 0


def bad_request(message, type_="invalid_request_error"):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.BadRequestError(
        message, response=httpx.Response(400, request=req),
        body={"type": "error", "error": {"type": type_, "message": message}})


@pytest.mark.parametrize("message", [
    "tools.5: Web search is not enabled for this organization. Enable it in Console settings.",
    "tools.5.type: web_search_20260318 is not available for your organization",
])
def test_web_search_refused_runs_without_it(db_session, session_factory, row, message):
    cache = {}
    client, _, r = run(session_factory, db_session, row, [bad_request(message), propose()],
                       cache=cache)
    names = [{t["name"] for t in c["tools"]} for c in client.messages.calls]
    assert "web_search" in names[0] and "web_search" not in names[1]
    assert cache[matcher.WEB_SEARCH_OFF] is True and r.status == "not_found"


@pytest.mark.parametrize("err", [
    bad_request("messages.0.content: text content blocks must be non-empty"),
    bad_request("web search quota exceeded", type_="rate_limit_error"),
], ids=["unrelated", "not_invalid_request"])
def test_unrelated_bad_request_does_not_drop_web_search(db_session, session_factory, row, err):
    cache = {}
    client, _, r = run(session_factory, db_session, row, [err, propose()], cache=cache)
    assert len(client.messages.calls) == 1 and matcher.WEB_SEARCH_OFF not in cache
    assert r.status == "error" and r.error == "Claude API error (BadRequestError, HTTP 400)"


def test_other_bad_request_is_row_error(db_session, session_factory, row):
    _, _, r = run(session_factory, db_session, row, [api_error(anthropic.BadRequestError, 400)])
    assert r.status == "error" and r.error == "Claude API error (BadRequestError, HTTP 400)"


def test_requires_key_connector_downgrades_even_if_claude_says_no(
        db_session, session_factory, row, monkeypatch):
    monkeypatch.setattr(catalogue, "check_series", ok_check)  # fred has no key set here
    _, _, r = run(session_factory, db_session, row, [
        propose(kind="builtin", source_slug="fred", series_id="CPIAUCSL", needs_key=False),
    ])
    assert r.status == "attention" and r.test["attention"] == ["needs key"]


# --- spend limits inside a row ----------------------------------------------------

def last_text(call):
    return call["messages"][-1]["content"][-1]


def test_row_spend_cap_nudges_then_accepts_proposal(db_session, session_factory, row,
                                                     monkeypatch):
    monkeypatch.setattr(catalogue, "list_sources", lambda s: {"builtin": [], "custom": []})
    big = usage(0, 120_000)  # 120k output tokens on Opus 5.5 = $2.40 > ROW_MAX_USD
    client, spent, r = run(session_factory, db_session, row, [
        msg(tool_use("list_sources", {}), u=big), propose(),
    ])
    assert spent >= matcher.ROW_MAX_USD
    assert last_text(client.messages.calls[1]) == {"type": "text",
                                                   "text": matcher.prompts.CAP_REACHED}
    assert r.status == "not_found"


def test_row_spend_cap_ends_row_when_no_proposal(db_session, session_factory, row,
                                                  monkeypatch):
    monkeypatch.setattr(catalogue, "list_sources", lambda s: {"builtin": [], "custom": []})
    client, _, r = run(session_factory, db_session, row, [
        msg(tool_use("list_sources", {}, id="a"), u=usage(0, 120_000)),
        msg(tool_use("list_sources", {}, id="b")),
    ])
    assert len(client.messages.calls) == 2
    assert r.status == "error" and r.error == "no proposal (budget reached)"


def test_batch_budget_stops_row(db_session, session_factory, row, monkeypatch):
    monkeypatch.setattr(catalogue, "list_sources", lambda s: {"builtin": [], "custom": []})
    db_session.get(AssistBatch, row.batch_id).budget_usd = Decimal("0.005")
    db_session.flush()
    client, _, r = run(session_factory, db_session, row, [
        msg(tool_use("list_sources", {}, id="a")),  # $0.008 >= $0.005
        msg(tool_use("list_sources", {}, id="b")),
    ])
    assert last_text(client.messages.calls[1])["text"] == matcher.prompts.CAP_REACHED
    assert r.status == "error" and r.error == "no proposal (budget reached)"


def test_monthly_cap_stops_paused_turn(db_session, session_factory, row):
    get_settings_row(db_session).monthly_cap_usd = Decimal("0.01")
    db_session.flush()
    server = SimpleNamespace(type="server_tool_use", id="s", name="web_search", input={})
    client, _, r = run(session_factory, db_session, row, [
        msg(server, stop="pause_turn", u=usage(0, 1000)),  # $0.02 >= the $0.01 cap
    ])
    assert len(client.messages.calls) == 1
    assert r.status == "error" and r.error == "no proposal (budget reached)"


def test_one_turn_runs_at_most_the_remaining_tool_calls(db_session, session_factory, row,
                                                         monkeypatch):
    ran = []
    monkeypatch.setattr(catalogue, "list_sources",
                        lambda s: ran.append(1) or {"builtin": [], "custom": []})
    many = msg(*[tool_use("list_sources", {}, id=f"t{i}") for i in range(14)])
    client, _, r = run(session_factory, db_session, row, [many, propose()])
    assert len(ran) == matcher.MAX_TOOL_CALLS
    results = tool_results(client.messages.calls[1])
    assert len(results) == 14  # every tool_use answered, in one message
    assert [x["content"] for x in results[12:]] == ["tool-call limit reached"] * 2
    assert all(x["is_error"] for x in results[12:])
    assert last_text(client.messages.calls[1])["text"] == matcher.prompts.CAP_REACHED
    assert r.status == "not_found"


def test_web_searches_count_toward_the_cap(db_session, session_factory, row, monkeypatch):
    ran = []
    monkeypatch.setattr(catalogue, "list_sources",
                        lambda s: ran.append(1) or {"builtin": [], "custom": []})
    client, _, _ = run(session_factory, db_session, row, [
        msg(tool_use("list_sources", {}), u=usage(searches=matcher.MAX_TOOL_CALLS)),
        propose(),
    ])
    assert ran == []
    (res,) = tool_results(client.messages.calls[1])
    assert res["is_error"] and res["content"] == "tool-call limit reached"


def test_tested_url_is_the_stored_url(db_session, session_factory, row, monkeypatch):
    seen = []
    monkeypatch.setattr(matcher, "run_link_test", lambda s, url, kind="auto", sel=None, **k:
                        seen.append(url) or {"status": "ok", "kind": "api",
                                             "json_preview": []})
    url = "https://data.example/v1?apikey=PUBLICDEMO&q=" + "x" * 2010
    _, _, r = run(session_factory, db_session, row, [propose(kind="custom", url=url)])
    assert seen == [r.proposal["url"]]
    assert "apikey=REDACTED" in r.proposal["url"] and len(r.proposal["url"]) > 2000


def test_setup_failure_marks_row_error(db_session, session_factory, row, monkeypatch):
    def boom(session):
        raise RuntimeError("no")

    monkeypatch.setattr(matcher, "build_scrubber", boom)
    _, spent, r = run(session_factory, db_session, row, [])
    assert spent == 0.0
    assert r.status == "error" and r.error == "unexpected error: RuntimeError"


# --- web search unavailable, persisted (final polish) ------------------------------

def _web_flag(db_session):
    db_session.expire_all()
    return get_settings_row(db_session).web_search_unavailable_at


def test_web_search_refused_is_persisted(db_session, session_factory, row):
    assert _web_flag(db_session) is None
    cache = {}
    run(session_factory, db_session, row,
        [bad_request("tools.5: Web search is not enabled for this organization."), propose()],
        cache=cache)
    assert _web_flag(db_session) is not None
    assert cache[matcher.ANSWERED] is True


def test_successful_web_search_clears_the_flag(db_session, session_factory, row):
    from datetime import datetime, timezone
    get_settings_row(db_session).web_search_unavailable_at = datetime.now(timezone.utc)
    db_session.flush()
    # an answer without a search leaves the flag
    run(session_factory, db_session, row, [propose()])
    assert _web_flag(db_session) is not None
    run(session_factory, db_session, row, [
        msg(tool_use("propose", proposal()), stop="tool_use", u=usage(searches=1))])
    assert _web_flag(db_session) is None


def test_failed_call_does_not_set_answered(db_session, session_factory, row):
    cache = {}
    run(session_factory, db_session, row, [api_error(anthropic.BadRequestError, 400)],
        cache=cache)
    assert matcher.ANSWERED not in cache
