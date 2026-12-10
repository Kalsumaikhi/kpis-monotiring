"""Ask Claude on a source (plan Task 5). Claude is a scripted fake; no network is touched."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app import credentials as creds
from app.api import deps
from app.api.main import create_app
from app.assist import advisor
from app.assist import client as aclient
from app.config import get_settings
from app.models import (
    AssistUsage,
    Credential,
    Run,
    Source,
    WatchSnapshot,
    WatchTarget,
)
from tests.conftest import api_client

AUTH = ("anyone", "secret")
CLAUDE_SECRET = "sk-ant-very-secret-value-123"
FRED_SECRET = "fred-secret-0123456789abcdef"
SITE_SECRET = "site-token-ABCDEFGHIJKLMNOP"
MODEL = "claude-opus-5-5"

ADVICE = {
    "summary": "FRED is fine apart from one failed run.",
    "findings": [
        {"severity": "warning", "finding": "The last run failed.", "action": "Check the key.",
         "where": "keys"},
        {"severity": "info", "finding": "Daily is more than needed.",
         "action": "Run it weekly.", "where": "schedule"},
    ],
}


# --- the fake SDK ---------------------------------------------------------------

def usage(i=2000, o=500):
    return SimpleNamespace(input_tokens=i, output_tokens=o, cache_creation_input_tokens=0,
                           cache_read_input_tokens=0, server_tool_use=None)


def answer(obj=ADVICE, stop="end_turn", raw=None):
    content = [SimpleNamespace(type="thinking", thinking="", signature="sig")]
    if obj is not None or raw is not None:
        content.append(SimpleNamespace(type="text", text=raw if raw is not None
                                       else json.dumps(obj)))
    return SimpleNamespace(content=content, stop_reason=stop, usage=usage(), model=MODEL,
                           stop_details=None)


class FakeMessages:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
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


@pytest.fixture(autouse=True)
def fresh_rate_limit():
    advisor._last_calls.clear()
    advisor._inflight.clear()
    yield
    advisor._last_calls.clear()
    advisor._inflight.clear()


@pytest.fixture
def claude_key(db_session):
    cred = Credential(name="Claude", kind="header", header_name="x-api-key",
                      secret_enc=creds.encrypt(CLAUDE_SECRET))
    db_session.add(cred)
    db_session.flush()
    aclient.get_settings_row(db_session).credential_id = cred.id
    db_session.flush()
    return cred


@pytest.fixture
def fred(db_session):
    cred = Credential(name="FRED key", kind="query", param_name="api_key",
                      secret_enc=creds.encrypt(FRED_SECRET))
    db_session.add(cred)
    db_session.flush()
    src = Source(slug="fred", name="FRED (St. Louis Fed)", area="economic", access="api",
                 credential_id=cred.id, config={"series": ["CPIAUCSL", "UNRATE"]})
    db_session.add(src)
    db_session.flush()
    base = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)
    for i in range(12):
        db_session.add(Run(source_id=src.id, status="ok", rows_total=100, added=i,
                           started_at=base + timedelta(days=i),
                           finished_at=base + timedelta(days=i, minutes=1)))
    db_session.add(Run(
        source_id=src.id, status="failed", started_at=base + timedelta(days=13),
        error=f"HTTPStatusError 400 for https://api.stlouisfed.org/x?api_key={FRED_SECRET}"))
    db_session.add(Run(source_id=src.id, status="ok", started_at=base + timedelta(days=14),
                       error="incomplete: 1 series missing", rows_total=50))
    db_session.flush()
    return src


@pytest.fixture
def custom(db_session):
    src = Source(slug="watch-acme", name="Acme stats", area="custom", access="watch")
    db_session.add(src)
    db_session.flush()
    t = WatchTarget(source_id=src.id, kpi_name="Acme index",
                    url=f"https://acme.example/data?page=2&token={SITE_SECRET}",
                    kind="page", selector="#value", last_status="error",
                    last_error=f"blocked; key {CLAUDE_SECRET}")
    db_session.add(t)
    db_session.flush()
    db_session.add(WatchSnapshot(target_id=t.id, content="Index value 104.2 " + "x" * 5000,
                                 content_hash="0" * 64, changed=False))
    db_session.flush()
    return src


@pytest.fixture
def api(db_session, session_factory, monkeypatch):
    monkeypatch.setattr(get_settings(), "dashboard_password", "secret")
    app = create_app()
    app.dependency_overrides[deps.get_session] = lambda: db_session
    app.dependency_overrides[deps.get_session_factory] = lambda: session_factory
    c = api_client(app)
    c.auth = AUTH
    return c


@pytest.fixture
def fake(monkeypatch):
    holder = {}

    def install(*script):
        holder["client"] = FakeClient(script)
        monkeypatch.setattr(aclient, "client_factory", lambda session: holder["client"])
        return holder["client"]
    return install


def post(api, slug="fred"):
    return api.post(f"/api/sources/{slug}/advice")


# --- build_context ----------------------------------------------------------------

def test_context_has_no_secrets(db_session, claude_key, fred, custom):
    ctx = advisor.build_context(db_session, "fred")
    dumped = json.dumps(ctx)
    for secret in (CLAUDE_SECRET, FRED_SECRET, SITE_SECRET):
        assert secret not in dumped
    assert "secret_enc" not in dumped
    assert ctx["slug"] == "fred" and ctx["name"] == "FRED (St. Louis Fed)"
    assert ctx["access"] == "api" and ctx["enabled"] is True and ctx["cron"]
    assert ctx["key_name"] == "FRED key" and ctx["key_set"] is True
    assert ctx["needs_key"] is True and ctx["needs_licence"] is False
    assert ctx["series"] == ["CPIAUCSL", "UNRATE"]
    assert len(ctx["runs"]) == 10
    latest, failed = ctx["runs"][0], ctx["runs"][1]
    assert latest["status"] == "ok" and latest["warnings"] == "incomplete: 1 series missing"
    assert latest["error"] is None
    assert failed["status"] == "failed" and "HTTPStatusError 400" in failed["error"]
    assert {"rows_total", "added", "altered", "removed"} <= set(latest)

    cctx = advisor.build_context(db_session, "watch-acme")
    dumped = json.dumps(cctx)
    for secret in (CLAUDE_SECRET, FRED_SECRET, SITE_SECRET):
        assert secret not in dumped
    (kpi,) = cctx["custom_kpis"]
    assert kpi["name"] == "Acme index" and kpi["last_status"] == "error"
    assert kpi["link"].startswith("https://acme.example/data?page=2&token=")
    assert "series" not in cctx and cctx["needs_key"] is False
    assert kpi["excerpt"].startswith("Index value 104.2")
    assert len(kpi["excerpt"]) <= advisor.EXCERPT_CHARS


def test_context_unknown_slug_raises(db_session):
    with pytest.raises(KeyError):
        advisor.build_context(db_session, "nope")


# --- the route --------------------------------------------------------------------

def test_advice_parsed(api, db_session, claude_key, fred, fake):
    client = fake(answer())
    r = post(api)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["slug"] == "fred" and d["source_name"] == "FRED (St. Louis Fed)"
    assert d["summary"] == ADVICE["summary"]
    assert d["findings"] == ADVICE["findings"]
    assert d["model"] == MODEL and d["cost_usd"] > 0

    (call,) = client.messages.calls
    assert call["model"] == MODEL
    assert call["thinking"] == {"type": "adaptive"}
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["fallbacks"] == "default"
    assert call["output_config"] == {"format": {"type": "json_schema",
                                                "schema": advisor.ADVICE_SCHEMA}}
    for banned in ("tools", "tool_choice", "temperature", "budget_tokens"):
        assert banned not in call
    assert [m["role"] for m in call["messages"]] == ["user"]  # no prefill
    (system,) = call["system"]
    assert system["cache_control"] == {"type": "ephemeral"} and system["text"] == advisor.SYSTEM
    sent = json.dumps(call["messages"])
    assert FRED_SECRET not in sent and CLAUDE_SECRET not in sent
    assert "CPIAUCSL" in sent

    (u,) = db_session.scalars(select(AssistUsage)).all()
    assert u.kind == "advice" and u.subject == "fred" and u.model == MODEL


def test_advice_output_cleaned_and_scrubbed(api, claude_key, fred, fake):
    fake(answer({"summary": f"key is {FRED_SECRET}", "findings": [
        {"severity": "urgent", "finding": "x" * 5000, "action": "do", "where": "elsewhere"},
        "not an object",
    ]}))
    d = post(api).json()
    assert FRED_SECRET not in json.dumps(d)
    (f,) = d["findings"]
    assert f["severity"] == "info" and f["where"] == "none"
    assert len(f["finding"]) <= advisor.TEXT_LIMIT


def test_rate_limit_429(api, db_session, claude_key, fred, fake):
    fake(answer(), answer())
    assert post(api).status_code == 200
    r = post(api)
    assert r.status_code == 429
    assert r.json()["detail"].startswith("try again in ") and r.json()["detail"].endswith(" s")
    assert int(r.headers["Retry-After"]) > 0
    # another source is not limited
    db_session.add(Source(slug="oecd", name="OECD", area="economic", access="api"))
    db_session.flush()
    assert post(api, "oecd").status_code == 200


def test_rate_limit_survives_restart(api, db_session, claude_key, fred, fake):
    """The in-process memory is gone; the assist_usage row still limits the source."""
    db_session.add(AssistUsage(kind="advice", subject="fred", model=MODEL,
                               cost_usd=Decimal("0.01")))
    db_session.flush()
    fake(answer())
    r = post(api)
    assert r.status_code == 429


def test_rate_limit_expires(api, db_session, claude_key, fred, fake, monkeypatch):
    db_session.add(AssistUsage(kind="advice", subject="fred", model=MODEL,
                               cost_usd=Decimal("0.01"),
                               at=datetime.now(UTC) - timedelta(seconds=61)))
    db_session.flush()
    fake(answer())
    assert post(api).status_code == 200
    # the in-process memory expires too
    now = advisor._clock()
    monkeypatch.setattr(advisor, "_clock", lambda: now + 61)
    db_session.execute(AssistUsage.__table__.delete())
    fake(answer())
    assert post(api).status_code == 200


def test_failed_call_does_not_hold_the_limit(api, claude_key, fred, fake):
    fake(api_error(anthropic.OverloadedError, 529))
    r = post(api)
    assert r.status_code == 503 and r.json()["detail"] == "Claude unavailable, try again"
    fake(answer())
    assert post(api).status_code == 200


def test_cap_402(api, db_session, claude_key, fred, fake):
    aclient.get_settings_row(db_session).monthly_cap_usd = Decimal("1.00")
    db_session.add(AssistUsage(kind="batch", model=MODEL, cost_usd=Decimal("1.50")))
    db_session.flush()
    client = fake(answer())
    r = post(api)
    assert r.status_code == 402 and r.json()["detail"] == "monthly cap reached"
    assert client.messages.calls == []


def test_unknown_slug_404(api, claude_key, fake):
    client = fake(answer())
    r = post(api, "nope")
    assert r.status_code == 404
    assert client.messages.calls == []


def test_not_ready_422(api, fred, fake):
    client = fake(answer())
    r = post(api)
    assert r.status_code == 422 and "Claude key" in r.json()["detail"]
    assert client.messages.calls == []


def test_csrf_header_required(api, claude_key, fred, fake):
    fake(answer())
    r = api.post("/api/sources/fred/advice", headers={"X-Requested-With": ""})
    assert r.status_code == 403


def test_refusal_message(api, db_session, claude_key, fred, fake):
    fake(answer(None, stop="refusal"))
    r = post(api)
    assert r.status_code == 502 and r.json()["detail"] == "Claude declined this request"
    # a refusal is billed: usage is recorded and the limit holds
    assert db_session.scalars(select(AssistUsage)).one().kind == "advice"
    assert post(api).status_code == 429


@pytest.mark.parametrize("resp, detail", [
    (answer(raw="{not json"), "Claude gave no usable answer"),
    (answer(raw="cut off", stop="max_tokens"), "Claude gave no usable answer (max_tokens)"),
    (answer(None), "Claude gave no usable answer"),
], ids=["bad_json", "max_tokens", "no_text"])
def test_unusable_answer_502(api, claude_key, fred, fake, resp, detail):
    fake(resp)
    r = post(api)
    assert r.status_code == 502 and r.json()["detail"] == detail


def test_key_rejected(api, db_session, claude_key, fred, fake):
    fake(api_error(anthropic.AuthenticationError, 401))
    r = post(api)
    assert r.status_code == 422 and r.json()["detail"] == "Claude key rejected"
    db_session.expire_all()
    assert db_session.get(Credential, claude_key.id).last_error == "key rejected"


def test_api_error_message_is_clean(api, claude_key, fred, fake):
    fake(api_error(anthropic.InternalServerError, 500))
    r = post(api)
    assert r.status_code == 502
    assert r.json()["detail"] == "Claude API error (InternalServerError, HTTP 500)"


def test_custom_source_advice(api, claude_key, custom, fake):
    client = fake(answer({"summary": "The link is blocked.", "findings": [
        {"severity": "problem", "finding": "Blocked", "action": "Use the API",
         "where": "custom_kpi"}]}))
    r = post(api, "watch-acme")
    assert r.status_code == 200, r.text
    assert r.json()["findings"][0]["where"] == "custom_kpi"
    sent = json.dumps(client.messages.calls[0]["messages"])
    assert "Acme index" in sent and SITE_SECRET not in sent and CLAUDE_SECRET not in sent


def test_setup_failure_is_a_clean_error(api, claude_key, fred, fake, monkeypatch):
    def boom(session):
        raise RuntimeError(f"broken {CLAUDE_SECRET}")

    real = advisor.build_scrubber
    client = fake(answer())
    monkeypatch.setattr(advisor, "build_scrubber", boom)
    r = post(api)
    assert r.status_code == 503
    assert r.json()["detail"] == "unexpected error (RuntimeError), try again"
    assert CLAUDE_SECRET not in r.text
    assert client.messages.calls == []
    # nothing was billed, so the slot was freed
    monkeypatch.setattr(advisor, "build_scrubber", real)
    assert post(api).status_code == 200


def test_settings_failure_is_a_clean_error(api, claude_key, fred, monkeypatch):
    def boom(session, settings=None):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(aclient, "key_problem", boom)
    r = post(api)
    assert r.status_code == 503 and r.json()["detail"].startswith("unexpected error")


# --- fix round 1 ------------------------------------------------------------------

def test_second_claim_is_refused(db_session, monkeypatch):
    wait, token = advisor.claim(db_session, "fred")
    assert wait == 0 and token is not None
    wait2, token2 = advisor.claim(db_session, "fred")
    assert wait2 > 0 and token2 is None
    # still in flight after the 60 s: refused
    now = advisor._clock()
    monkeypatch.setattr(advisor, "_clock", lambda: now + 61)
    assert advisor.claim(db_session, "fred") == (advisor.INFLIGHT_WAIT_S, None)
    # unbilled and finished: free again
    advisor.release("fred", token)
    advisor.finish("fred")
    assert advisor.claim(db_session, "fred")[0] == 0


def test_stale_release_does_not_free_newer_claim(db_session, monkeypatch):
    _, old = advisor.claim(db_session, "fred")
    advisor.finish("fred")
    now = advisor._clock()
    monkeypatch.setattr(advisor, "_clock", lambda: now + 61)
    _, new = advisor.claim(db_session, "fred")
    assert new != old
    advisor.release("fred", old)  # a late release from the old request
    advisor.finish("fred")
    assert advisor._last_calls["fred"] == new
    assert advisor.claim(db_session, "fred")[0] > 0


def test_source_deleted_mid_request_404(api, claude_key, fred, fake, monkeypatch):
    def gone(session, slug, scrubber=None):
        raise advisor.UnknownSource(slug)

    real = advisor.build_context
    client = fake(answer())
    monkeypatch.setattr(advisor, "build_context", gone)
    r = post(api)
    assert r.status_code == 404 and r.json()["detail"] == "source not found"
    assert client.messages.calls == []
    monkeypatch.setattr(advisor, "build_context", real)
    assert post(api).status_code == 200  # unbilled: the slot was freed


def test_usage_retried_in_fresh_session(api, db_session, claude_key, fred, fake, monkeypatch):
    real = advisor.record_usage
    calls = []

    def flaky(session, *a, **k):
        calls.append(session)
        if len(calls) == 1:
            raise RuntimeError("db hiccup")
        return real(session, *a, **k)

    monkeypatch.setattr(advisor, "record_usage", flaky)
    fake(answer(), answer())
    r = post(api)
    assert r.status_code == 200 and r.json()["cost_usd"] > 0
    assert len(calls) == 2 and calls[1] is not calls[0]
    (u,) = db_session.scalars(select(AssistUsage)).all()
    assert u.kind == "advice" and u.subject == "fred"
    assert post(api).status_code == 429


def test_usage_lost_still_keeps_slot(api, db_session, claude_key, fred, fake, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(advisor, "record_usage", broken)
    fake(answer(), answer())
    r = post(api)
    assert r.status_code == 200 and r.json()["cost_usd"] == 0
    assert db_session.scalars(select(AssistUsage)).all() == []
    assert post(api).status_code == 429  # billed: the in-process slot is kept


def test_error_after_answer_is_billed(api, claude_key, fred, fake, monkeypatch):
    def boom(obj, scrubber):
        raise RuntimeError("bad")

    monkeypatch.setattr(advisor, "_clean", boom)
    fake(answer(), answer())
    r = post(api)
    assert r.status_code == 502 and r.json()["detail"] == "unexpected error (RuntimeError)"
    assert post(api).status_code == 429


def test_cache_tokens_priced_by_client_cost(api, db_session, claude_key, fred, fake):
    resp = answer()
    resp.usage = SimpleNamespace(input_tokens=2000, output_tokens=500,
                                 cache_creation_input_tokens=3000,
                                 cache_read_input_tokens=10000, server_tool_use=None)
    fake(resp)
    assert post(api).status_code == 200
    (u,) = db_session.scalars(select(AssistUsage)).all()
    want = aclient.cost(MODEL, 2000, 500, cache_read=10000, cache_write=3000)
    assert float(u.cost_usd) == pytest.approx(want, abs=1e-6)
    assert want != aclient.cost(MODEL, 15000, 500)  # cache tokens are not priced as input
    assert u.input_tokens == 15000


# --- final polish: the Claude key's last use ---------------------------------------

def test_advice_marks_the_claude_key_used(api, db_session, claude_key, fred, fake):
    claude_key.last_error = "key rejected"
    db_session.flush()
    fake(answer())
    assert post(api).status_code == 200
    db_session.expire_all()
    key = db_session.get(Credential, claude_key.id)
    assert key.last_used_at is not None and key.last_error is None


def test_failed_advice_does_not_mark_the_key(api, db_session, claude_key, fred, fake):
    fake(api_error(anthropic.InternalServerError, 500))
    assert post(api).status_code == 502
    db_session.expire_all()
    assert db_session.get(Credential, claude_key.id).last_used_at is None
