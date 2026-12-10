"""Assistant batches: API, worker loop, budget, key failures and adding rows (plan Task 4).

Claude is the scripted fake from the matcher tests; link tests that would leave the machine
are either blocked by the real fetcher (internal addresses) or replaced. No network."""

from __future__ import annotations

import itertools
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import credentials as creds
from app.api import deps
from app.api.main import create_app
from app.assist import batches, catalogue, matcher
from app.assist import client as aclient
from app.assist.client import get_settings_row
from app.config import get_settings
from app.models import (
    AssistBatch, AssistRow, AssistUsage, Credential, Run, Source, WatchTarget,
)
from app.worker import build_scheduler
from tests.conftest import api_client
from tests.test_assist_matcher import (
    FakeClient, api_error, msg, propose, text, tool_use, usage,
)

AUTH = ("anyone", "secret")
SECRET = "sk-ant-batch-secret-456"
ROW_USD = 0.20  # 50,000 uncached input tokens on claude-opus-5-5 ($4 / M)


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())


@pytest.fixture
def serial(monkeypatch):
    """PARALLEL = 1 for tests that run the real matcher: the test sessions share one DB
    connection, which match_row would hold for a whole row in two threads at once. The
    parallel paths are tested with locked_factory and stand-in rows."""
    monkeypatch.setattr(batches, "PARALLEL", 1)


@pytest.fixture
def locked_factory(db_session):
    """Sessions on the test connection, one at a time across threads (each `with` block
    holds the lock), so the real PARALLEL = 2 fan-out can run against the test DB."""
    conn = db_session.get_bind()
    lock = threading.RLock()

    class Locked:
        def __enter__(self):
            lock.acquire()
            self.s = Session(bind=conn, join_transaction_mode="create_savepoint")
            return self.s

        def __exit__(self, *exc):
            try:
                self.s.close()
            finally:
                lock.release()
    return Locked


@pytest.fixture(autouse=True)
def public_hosts(monkeypatch):
    """Treat named hosts as public without DNS (no network in tests); IP literals keep the
    real check, so 127.0.0.1 stays blocked."""
    from app.connectors.watch import fetch
    real = fetch.destination_allowed
    monkeypatch.setattr(batches, "destination_allowed",
                        lambda h: real(h) if h[0].isdigit() else True)


@pytest.fixture
def client(db_session, session_factory, monkeypatch):
    monkeypatch.setattr(get_settings(), "dashboard_password", "secret")
    app = create_app()
    app.dependency_overrides[deps.get_session] = lambda: db_session
    app.dependency_overrides[deps.get_session_factory] = lambda: session_factory
    c = api_client(app)
    c.auth = AUTH
    return c


@pytest.fixture
def claude_key(db_session):
    cred = Credential(name="Claude", kind="header", header_name="x-api-key",
                      secret_enc=creds.encrypt(SECRET))
    db_session.add(cred)
    db_session.flush()
    get_settings_row(db_session).credential_id = cred.id
    db_session.commit()
    return cred


@pytest.fixture
def fake(monkeypatch):
    """Install a scripted Claude as client_factory; returns a setter for the script."""
    holder = {}

    def install(script):
        holder["client"] = FakeClient(script)
        monkeypatch.setattr(aclient, "client_factory", lambda session: holder["client"])
        return holder["client"]
    return install


@pytest.fixture
def series_ok(monkeypatch):
    def check(session, http, slug, series_id):
        return {"ok": True, "name": f"Series {series_id}", "latest_period": "2026-10",
                "latest_value": "1.5", "fetched": True, "error": None}
    monkeypatch.setattr(catalogue, "check_series", check)


@pytest.fixture
def fred_ready(db_session):
    """FRED with its key set, so a verified FRED series is `ready`, not `attention`."""
    cred = Credential(name="FRED key", kind="query", param_name="api_key",
                      secret_enc=creds.encrypt("fred-key-0123456789"))
    db_session.add(cred)
    db_session.flush()
    return fred_source(db_session, credential_id=cred.id, enabled=True)


def make_batch(session, rows, status="draft", **kw):
    b = AssistBatch(status=status, **kw)
    session.add(b)
    session.flush()
    out = []
    for n, r in enumerate(rows):
        if isinstance(r, str):
            r = {"kpi_name": r, "source_name": "FRED"}
        row = AssistRow(batch_id=b.id, position=n, **r)
        session.add(row)
        out.append(row)
    session.commit()
    return b, out


def costly_propose(**kw):
    m = propose(**kw)
    m.usage = usage(i=50_000, o=0)
    return m


def builtin(series="CPIAUCSL", **kw):
    return {"kind": "builtin", "source_slug": "fred", "series_id": series, "kpi_name": "CPI",
            "confidence": "high", "needs_key": False, "needs_licence": False, "notes": "",
            "page_kind": "auto", "url": None, "selector": None, "indicator": None,
            "alternatives": [], **kw}


def custom(url="https://stats.example.org/cpi", **kw):
    return {**builtin(), "kind": "custom", "source_slug": None, "series_id": None,
            "url": url, **kw}


def ready_row(session, batch, proposal, status="ready", attention=(), **kw):
    n = session.scalar(select(AssistRow.position).where(AssistRow.batch_id == batch.id)
                       .order_by(AssistRow.position.desc()).limit(1))
    row = AssistRow(batch_id=batch.id, position=(n or 0) + 1,
                    kpi_name=kw.pop("kpi_name", "Consumer prices"),
                    source_name=kw.pop("source_name", "Stats Office"), status=status,
                    proposal=proposal, test={"kind": proposal["kind"], "attention": list(attention)},
                    **kw)
    session.add(row)
    session.commit()
    return row


def fred_source(session, **kw):
    src = Source(slug="fred", name="FRED", area="economy", access="api", **kw)
    session.add(src)
    session.commit()
    return src


# --- creating and starting ------------------------------------------------------

def test_create_batch_returns_estimate(client, db_session):
    r = client.post("/api/assist/batches", json={"rows": [
        {"kpi_name": "GDP", "source_name": "IMF"},
        {"kpi_name": "CPI", "source_name": "FRED", "notes": "US"},
        {"kpi_name": "cpi ", "source_name": "fred", "notes": "us"},  # duplicate, merged
    ]})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["estimate_usd"] == pytest.approx(2 * batches.ROW_ESTIMATE_USD)
    assert d["minutes"] == 1 and d["rows"] == 2
    b = db_session.get(AssistBatch, d["id"])
    assert b.status == "draft"
    rows = db_session.scalars(select(AssistRow).where(AssistRow.batch_id == b.id)
                              .order_by(AssistRow.position)).all()
    assert [(x.kpi_name, x.source_name, x.notes, x.status) for x in rows] == [
        ("GDP", "IMF", None, "queued"), ("CPI", "FRED", "US", "queued")]


@pytest.mark.parametrize("rows", [[], [{"kpi_name": "", "source_name": "IMF"}],
                                  [{"kpi_name": "GDP", "source_name": "x" * 201}]])
def test_create_batch_validates_rows(client, rows):
    assert client.post("/api/assist/batches", json={"rows": rows}).status_code == 422


def test_create_batch_over_200_refused(client):
    rows = [{"kpi_name": f"K{n}", "source_name": "IMF"} for n in range(201)]
    r = client.post("/api/assist/batches", json={"rows": rows})
    assert r.status_code == 422
    assert "split into batches of 200" in r.text


def test_estimate_uses_history(db_session):
    assert batches.estimate(db_session, 4) == pytest.approx(4 * batches.ROW_ESTIMATE_USD)
    b, rows = make_batch(db_session, [f"K{n}" for n in range(12)], status="done")
    for n, row in enumerate(rows[:9]):
        row.status, row.cost_usd = "ready", Decimal("0.05")
    db_session.commit()
    assert batches.estimate(db_session, 1) == pytest.approx(batches.ROW_ESTIMATE_USD)  # 9 < 10
    rows[9].status, rows[9].cost_usd = "error", Decimal("0.15")
    rows[10].status = "skipped_budget"  # never checked: not counted
    db_session.commit()
    assert batches.estimate(db_session, 10) == pytest.approx(10 * (0.45 + 0.15) / 10)


def test_start_requires_ready(client, db_session):
    b, _ = make_batch(db_session, ["CPI"])
    r = client.post(f"/api/assist/batches/{b.id}/start")
    assert r.status_code == 422
    assert r.json()["detail"] == ("Claude assistant not ready: no Claude key chosen: pick one "
                                  "on the Claude assistant card")
    assert db_session.get(AssistBatch, b.id).status == "draft"


def test_start_sets_budget_and_queues(client, db_session, claude_key):
    b, _ = make_batch(db_session, ["CPI", "GDP"])
    r = client.post(f"/api/assist/batches/{b.id}/start")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "queued"
    assert d["estimate_usd"] == pytest.approx(0.30)
    assert d["budget_usd"] == pytest.approx(0.60)
    assert client.post(f"/api/assist/batches/{b.id}/start").status_code == 409  # not a draft
    assert client.post("/api/assist/batches/999999/start").status_code == 404


def test_one_active_batch_409(client, db_session, claude_key, monkeypatch):
    b1, _ = make_batch(db_session, ["CPI"])
    b2, _ = make_batch(db_session, ["GDP"])
    assert client.post(f"/api/assist/batches/{b1.id}/start").status_code == 200
    r = client.post(f"/api/assist/batches/{b2.id}/start")
    assert r.status_code == 409 and r.json()["detail"] == "a batch is already running"
    # the race the pre-check can lose: the unique index answers, still a clean 409
    monkeypatch.setattr(batches, "_active_batch", lambda session: None)
    r = client.post(f"/api/assist/batches/{b2.id}/start")
    assert r.status_code == 409 and r.json()["detail"] == "a batch is already running"
    assert db_session.get(AssistBatch, b2.id).status == "draft"


def test_monthly_cap_402(client, db_session, claude_key):
    get_settings_row(db_session).monthly_cap_usd = Decimal("1.00")
    db_session.add(AssistUsage(kind="advice", cost_usd=Decimal("0.90")))
    db_session.commit()
    b, _ = make_batch(db_session, ["CPI"])  # estimate 0.15 > 0.10 left
    r = client.post(f"/api/assist/batches/{b.id}/start")
    assert r.status_code == 402 and r.json()["detail"] == "monthly Claude cap reached"
    get_settings_row(db_session).monthly_cap_usd = Decimal("0")  # 0 = no cap
    db_session.commit()
    assert client.post(f"/api/assist/batches/{b.id}/start").status_code == 200


# --- running ------------------------------------------------------------------------

def test_run_batch_done(serial, db_session, session_factory, claude_key, fake, series_ok, fred_ready):
    b, rows = make_batch(db_session, ["CPI", "Nothing"], status="running",
                         budget_usd=Decimal("1"))
    c = fake([propose(**builtin()), propose(kind="none", notes="no source")])
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    assert [db_session.get(AssistRow, r.id).status for r in rows] == ["ready", "not_found"]
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "done" and batch.finished_at is not None and batch.error is None
    assert all(db_session.get(AssistRow, r.id).cost_usd > 0 for r in rows)
    assert len(c.messages.calls) == 2


def test_budget_stops_batch_cleanly(serial, db_session, session_factory, claude_key, fake, series_ok, fred_ready):
    b, rows = make_batch(db_session, [f"K{n}" for n in range(5)], status="running",
                         budget_usd=Decimal("0.30"))
    fake([costly_propose(**builtin()) for _ in range(5)])
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    statuses = [db_session.get(AssistRow, r.id).status for r in rows]
    assert statuses == ["ready", "ready", "skipped_budget", "skipped_budget", "skipped_budget"]
    assert db_session.get(AssistRow, rows[2].id).error == "Not checked (budget)"
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "stopped" and batch.error == "batch budget reached"
    assert float(batch.cost_usd) == pytest.approx(2 * ROW_USD)
    assert float(db_session.get(AssistRow, rows[0].id).cost_usd) == pytest.approx(ROW_USD)


def test_last_row_over_budget_ends_done(client, serial, db_session, session_factory,
                                        claude_key, fake, series_ok, fred_ready):
    """The limits apply only to a row waiting to start: when the last retried row takes
    the spend past the budget, every row was checked and the batch ends done, not stopped."""
    b, rows = make_batch(db_session, ["A", "B"], status="stopped", budget_usd=Decimal("0.30"),
                         cost_usd=Decimal("0.30"), error="batch budget reached")
    rows[0].status = "ready"
    rows[1].status, rows[1].error = "skipped_budget", "Not checked (budget)"
    db_session.commit()
    assert client.post(f"/api/assist/rows/{rows[1].id}/retry").status_code == 200
    db_session.expire_all()
    assert float(db_session.get(AssistBatch, b.id).budget_usd) == pytest.approx(0.60)
    big = propose(**builtin())
    big.usage = usage(i=100_000, o=0)  # $0.40: the spend ends at 0.70, past the 0.60 budget
    fake([big])
    assert batches.poll_assist_once(session_factory) == 1
    db_session.expire_all()
    batch = db_session.get(AssistBatch, b.id)
    assert float(batch.cost_usd) == pytest.approx(0.70)
    assert db_session.get(AssistRow, rows[1].id).status == "ready"
    assert (batch.status, batch.error) == ("done", None)


def test_monthly_cap_stops_batch(serial, db_session, session_factory, claude_key, fake, series_ok, fred_ready):
    get_settings_row(db_session).monthly_cap_usd = Decimal("1.00")
    db_session.add(AssistUsage(kind="advice", cost_usd=Decimal("0.85")))
    b, rows = make_batch(db_session, ["A", "B", "C"], status="running",
                         budget_usd=Decimal("10"))
    fake([costly_propose(**builtin()) for _ in range(3)])
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    assert [db_session.get(AssistRow, r.id).status for r in rows] == [
        "ready", "skipped_budget", "skipped_budget"]
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "stopped" and batch.error == "monthly Claude cap reached"


def test_key_rejected_ends_batch(serial, db_session, session_factory, claude_key, fake):
    import anthropic
    b, rows = make_batch(db_session, ["A", "B", "C"], status="running",
                         budget_usd=Decimal("10"))
    fake([api_error(anthropic.AuthenticationError, 401)])
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    got = [(db_session.get(AssistRow, r.id).status, db_session.get(AssistRow, r.id).error)
           for r in rows]
    assert got == [("error", "Claude key rejected")] * 3
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "failed" and batch.error == "Claude key rejected"
    assert db_session.get(Credential, claude_key.id).last_error == "key rejected"


def test_key_missing_ends_batch(serial, db_session, session_factory, claude_key):
    # client_factory is the real one: the chosen key was deleted before the batch ran
    db_session.delete(claude_key)
    db_session.commit()
    b, rows = make_batch(db_session, ["A", "B"], status="running", budget_usd=Decimal("10"))
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    assert [db_session.get(AssistRow, r.id).error for r in rows] == ["Claude key missing"] * 2
    assert all(db_session.get(AssistRow, r.id).status == "error" for r in rows)
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "failed" and batch.error == "Claude key missing"


def test_key_deleted_mid_batch_ends_batch(serial, db_session, session_factory, claude_key, fake,
                                          series_ok, fred_ready):
    b, rows = make_batch(db_session, ["A", "B", "C"], status="running",
                         budget_usd=Decimal("10"))
    first = propose(**builtin())
    c = fake([first, propose(**builtin()), propose(**builtin())])
    real_create = c.messages.create

    def create(**kw):
        out = real_create(**kw)
        with session_factory() as s:  # the owner deletes the key while row A runs
            s.delete(s.get(Credential, claude_key.id))
            s.commit()
        return out
    c.messages.create = create
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    got = [db_session.get(AssistRow, r.id) for r in rows]
    assert got[0].status == "ready"
    assert [(r.status, r.error) for r in got[1:]] == [("error", "Claude key missing")] * 2
    assert db_session.get(AssistBatch, b.id).status == "failed"


def test_rows_run_two_at_a_time_with_one_cache(db_session, locked_factory, monkeypatch,
                                               claude_key):
    """The real fan-out (PARALLEL = 2) with a stand-in match_row."""
    assert batches.PARALLEL == 2
    b, rows = make_batch(db_session, [f"K{n}" for n in range(5)], status="running",
                         budget_usd=Decimal("10"))
    monkeypatch.setattr(aclient, "client_factory", lambda session: object())
    lock, live, seen = threading.Lock(), [0], {"max": 0, "caches": set(), "ids": []}

    def fake_match(factory, row_id, client, cache=None, http=None):
        with lock:
            live[0] += 1
            seen["max"] = max(seen["max"], live[0])
            seen["caches"].add(id(cache))
            seen["ids"].append(row_id)
        time.sleep(0.05)
        with factory() as s:
            s.execute(update(AssistRow).where(AssistRow.id == row_id).values(status="ready"))
            s.commit()
        with lock:
            live[0] -= 1
        return 0.01
    monkeypatch.setattr(matcher, "match_row", fake_match)
    batches.run_batch(locked_factory, b.id)
    assert seen["max"] == 2 and len(seen["caches"]) == 1
    assert sorted(seen["ids"]) == sorted(r.id for r in rows)
    db_session.expire_all()
    assert all(float(db_session.get(AssistRow, r.id).cost_usd) == pytest.approx(0.01)
               for r in rows)
    assert db_session.get(AssistBatch, b.id).status == "done"


def _bumping_match(batch_id, cost=ROW_USD, delay=0.2, first_delay=None):
    """A stand-in match_row that spends `cost` after `delay` s, as match_row's per-response
    accounting does (batch counter and usage ledger), and marks the row ready. With
    `first_delay`, the first call finishes after that many seconds instead, so it ends while
    the second row is still in flight."""
    calls = itertools.count()
    def match(factory, row_id, client, cache=None, http=None):
        n = next(calls)
        time.sleep(first_delay if n == 0 and first_delay is not None else delay)
        with factory() as s:
            s.execute(update(AssistBatch).where(AssistBatch.id == batch_id).values(
                cost_usd=AssistBatch.cost_usd + Decimal(str(cost))))
            s.execute(update(AssistRow).where(AssistRow.id == row_id).values(status="ready"))
            s.add(AssistUsage(kind="batch", cost_usd=Decimal(str(cost))))  # the month's ledger
            s.commit()
        return cost
    return match


def test_parallel_rows_do_not_overshoot_budget(db_session, locked_factory, monkeypatch,
                                               claude_key):
    """Plan numbers with the real PARALLEL = 2: $0.20 per row, $0.30 budget. The row in
    flight counts at one row's estimate, so the third row never starts."""
    assert batches.PARALLEL == 2
    b, rows = make_batch(db_session, [f"K{n}" for n in range(5)], status="running",
                         budget_usd=Decimal("0.30"))
    monkeypatch.setattr(aclient, "client_factory", lambda session: object())
    # The first row ends while the second is still running: only the in-flight reserve
    # stops a third row from starting then.
    monkeypatch.setattr(matcher, "match_row",
                        _bumping_match(b.id, delay=0.5, first_delay=0.05))
    batches.run_batch(locked_factory, b.id)
    db_session.expire_all()
    assert [db_session.get(AssistRow, r.id).status for r in rows] == [
        "ready", "ready", "skipped_budget", "skipped_budget", "skipped_budget"]
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "stopped" and float(batch.cost_usd) == pytest.approx(0.40)


def test_parallel_rows_do_not_overshoot_cap(db_session, locked_factory, monkeypatch,
                                            claude_key):
    get_settings_row(db_session).monthly_cap_usd = Decimal("1.00")
    db_session.add(AssistUsage(kind="advice", cost_usd=Decimal("0.85")))  # 0.15 left
    b, rows = make_batch(db_session, ["A", "B", "C"], status="running", budget_usd=Decimal("10"))
    monkeypatch.setattr(aclient, "client_factory", lambda session: object())
    monkeypatch.setattr(matcher, "match_row", _bumping_match(b.id))
    batches.run_batch(locked_factory, b.id)
    db_session.expire_all()
    # the row in flight reserves 0.15, all that is left: the second row never starts
    assert [db_session.get(AssistRow, r.id).status for r in rows] == [
        "ready", "skipped_budget", "skipped_budget"]
    assert db_session.get(AssistBatch, b.id).error == "monthly Claude cap reached"


def test_requeued_during_drain_is_run(db_session, session_factory, serial, monkeypatch,
                                      claude_key):
    """_finalise returns False when a row was re-queued after the drain: the loop runs it."""
    b, rows = make_batch(db_session, ["A", "B"], status="running", budget_usd=Decimal("10"))
    monkeypatch.setattr(aclient, "client_factory", lambda session: object())
    ran = []

    def match(factory, row_id, client, cache=None, http=None):
        ran.append(row_id)
        with factory() as s:
            s.execute(update(AssistRow).where(AssistRow.id == row_id).values(status="ready"))
            s.commit()
        return 0.0
    monkeypatch.setattr(matcher, "match_row", match)
    real_drain = batches._drain
    calls = [0]

    def drain(*a, **k):
        out = real_drain(*a, **k)
        calls[0] += 1
        if calls[0] == 1:  # a retry lands between the drain and _finalise
            with session_factory() as s:
                s.execute(update(AssistRow).where(AssistRow.id == rows[0].id)
                          .values(status="queued"))
                s.commit()
        return out
    monkeypatch.setattr(batches, "_drain", drain)
    batches.run_batch(session_factory, b.id)
    assert ran == [rows[0].id, rows[1].id, rows[0].id] and calls[0] == 2
    db_session.expire_all()
    assert db_session.get(AssistBatch, b.id).status == "done"


def test_no_row_left_checking_in_an_ended_batch(db_session, session_factory, serial,
                                                monkeypatch, claude_key):
    b, rows = make_batch(db_session, ["A", "B"], status="running", budget_usd=Decimal("10"))
    rows[1].status = "checking"  # e.g. claimed by a worker that died
    db_session.commit()
    monkeypatch.setattr(aclient, "client_factory", lambda session: object())
    monkeypatch.setattr(matcher, "match_row", _bumping_match(b.id, cost=0.0, delay=0))
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    r = db_session.get(AssistRow, rows[1].id)
    assert (r.status, r.error) == ("error", batches.LEFTOVER)
    assert db_session.get(AssistBatch, b.id).status == "done"


def test_shutdown_leaves_batch_queued(db_session, session_factory, serial, monkeypatch,
                                      claude_key):
    b, rows = make_batch(db_session, ["A", "B", "C"], status="running",
                         budget_usd=Decimal("10"))
    monkeypatch.setattr(aclient, "client_factory", lambda session: object())
    stop = threading.Event()
    inner = _bumping_match(b.id, cost=0.0, delay=0)

    def match(*a, **k):
        stop.set()  # SIGTERM while the first row runs
        return inner(*a, **k)
    monkeypatch.setattr(matcher, "match_row", match)
    batches.run_batch(session_factory, b.id, stop)
    db_session.expire_all()
    assert [db_session.get(AssistRow, r.id).status for r in rows] == ["ready", "queued", "queued"]
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "queued" and batch.finished_at is None
    assert batches.poll_assist_once(session_factory, stop) == 0  # stopping: claims nothing


def test_assist_worker_runs_one_batch_thread(monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = []

    def poll_once(sf, stop_event):
        calls.append(stop_event)
        started.set()
        release.wait(5)
        return 1
    monkeypatch.setattr(batches, "poll_assist_once", poll_once)
    w = batches.AssistWorker(object())
    assert w.poll() is True
    assert started.wait(5)
    assert w.poll() is False  # a batch is running: returns at once, no second thread
    release.set()
    w.stop(5)
    assert calls == [w.stop_event] and w.stop_event.is_set()
    assert w.poll() is False  # stopped


def test_key_rejected_keeps_row_cost(db_session, session_factory, serial, claude_key, fake):
    import anthropic
    b, rows = make_batch(db_session, ["A", "B"], status="running", budget_usd=Decimal("10"))
    fake([msg(tool_use("list_sources", {}), u=usage(i=50_000, o=0)),
          api_error(anthropic.AuthenticationError, 401)])
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    r = db_session.get(AssistRow, rows[0].id)
    assert r.error == "Claude key rejected"
    assert float(r.cost_usd) == pytest.approx(ROW_USD)


def test_unexpected_row_failure_is_a_row_error(serial, db_session, session_factory, claude_key, fake):
    b, rows = make_batch(db_session, ["A"], status="running", budget_usd=Decimal("10"))
    fake([msg(text("hmm"), stop="end_turn")])
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    r = db_session.get(AssistRow, rows[0].id)
    assert (r.status, r.error) == ("error", "no proposal (end_turn)")
    assert db_session.get(AssistBatch, b.id).status == "done"


def test_poll_assist_once(serial, db_session, session_factory, claude_key, fake, series_ok, fred_ready):
    assert batches.poll_assist_once(session_factory) == 0
    old, _ = make_batch(db_session, ["A"], status="done")
    b, rows = make_batch(db_session, ["CPI"], status="queued", budget_usd=Decimal("1"))
    fake([propose(**builtin())])
    assert batches.poll_assist_once(session_factory) == 1
    db_session.expire_all()
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "done" and batch.started_at is not None
    assert db_session.get(AssistRow, rows[0].id).status == "ready"
    assert db_session.get(AssistBatch, old.id).status == "done"


def test_reset_stale(db_session, session_factory):
    b, rows = make_batch(db_session, ["A", "B", "C"], status="running")
    rows[0].status, rows[1].status = "checking", "ready"
    done, drows = make_batch(db_session, ["D"], status="done")
    drows[0].status = "checking"  # left behind in a batch that has ended
    db_session.commit()
    assert batches.reset_stale(session_factory) == (1, 1)
    db_session.expire_all()
    assert db_session.get(AssistBatch, b.id).status == "queued"
    assert [db_session.get(AssistRow, r.id).status for r in rows] == ["queued", "ready", "queued"]
    assert db_session.get(AssistBatch, done.id).status == "done"
    d = db_session.get(AssistRow, drows[0].id)
    assert (d.status, d.error) == ("error", "worker restarted")


def test_purge_old(db_session, session_factory):
    now = datetime.now(timezone.utc)
    old, orows = make_batch(db_session, ["A"], status="done", created_at=now - timedelta(days=91))
    new, _ = make_batch(db_session, ["B"], status="done", created_at=now - timedelta(days=89))
    old_id, row_id, new_id = old.id, orows[0].id, new.id
    assert batches.purge_old(session_factory) == 1
    db_session.expunge_all()
    assert db_session.get(AssistBatch, old_id) is None
    assert db_session.get(AssistRow, row_id) is None
    assert db_session.get(AssistBatch, new_id) is not None


def test_worker_registers_poll_assist(session_factory, monkeypatch):
    from app import worker
    monkeypatch.setattr(worker, "reload_jobs", lambda *a, **k: None)
    sched = build_scheduler(session_factory, None, attempts=type("A", (), {"poll": lambda self: None})())
    jobs = {j.id: j for j in sched.get_jobs()}
    assert jobs["poll-assist"].max_instances == 1
    assert jobs["poll-assist"].trigger.interval == timedelta(seconds=5)
    assert jobs["purge-assist"].trigger.interval == timedelta(days=1)


# --- reading, editing, retrying --------------------------------------------------

def test_get_batch_and_list(client, db_session):
    b, rows = make_batch(db_session, ["CPI", "GDP"], status="done")
    rows[0].status, rows[0].proposal = "ready", builtin()
    rows[0].test = {"kind": "builtin", "attention": []}
    db_session.commit()
    r = client.get(f"/api/assist/batches/{b.id}")
    assert r.status_code == 200
    d = r.json()
    assert d["id"] == b.id and d["status"] == "done"
    assert d["counts"] == {"queued": 1, "ready": 1}
    assert [x["kpi_name"] for x in d["rows"]] == ["CPI", "GDP"]
    assert d["rows"][0]["proposal"]["series_id"] == "CPIAUCSL"
    assert d["rows"][0]["addable"] is True and d["rows"][1]["addable"] is False
    assert d["rows"][0]["kpi_name_to_save"] is None  # a built-in row saves a series id
    rows[1].status, rows[1].proposal = "ready", custom(kpi_name="Gross domestic product")
    rows[1].test = {"kind": "custom", "attention": []}
    db_session.commit()
    d = client.get(f"/api/assist/batches/{b.id}").json()
    assert d["rows"][1]["kpi_name_to_save"] == "Gross domestic product"
    assert client.get("/api/assist/batches/999999").status_code == 404
    lst = client.get("/api/assist/batches?limit=1").json()
    assert len(lst) == 1 and "rows" not in lst[0]


def test_patch_row_reverifies(client, db_session, series_ok):
    b, rows = make_batch(db_session, ["CPI"], status="done")
    rows[0].status, rows[0].error = "error", "no proposal (end_turn)"
    db_session.commit()
    fred_source(db_session, credential_id=None, enabled=False)
    r = client.patch(f"/api/assist/rows/{rows[0].id}", json={"proposal": builtin()})
    assert r.status_code == 200, r.text
    d = r.json()
    # check passed, but FRED needs a key that is not set
    assert d["status"] == "attention" and d["test"]["attention"] == ["needs key"]
    assert d["error"] is None and d["proposal"]["series_id"] == "CPIAUCSL"
    with respx.mock:  # the real link test refuses an internal address, no request sent
        r = client.patch(f"/api/assist/rows/{rows[0].id}",
                         json={"proposal": custom(url="http://127.0.0.1/x")})
    d = r.json()
    assert d["status"] == "attention" and "destination not allowed" in d["test"]["error"]
    assert d["addable"] is False


def test_patch_row_validates(client, db_session):
    b, rows = make_batch(db_session, ["CPI"], status="done")
    bad = {**builtin(), "kind": "magic"}
    assert client.patch(f"/api/assist/rows/{rows[0].id}", json={"proposal": bad}).status_code == 422
    extra = {**builtin(), "surprise": 1}
    assert client.patch(f"/api/assist/rows/{rows[0].id}", json={"proposal": extra}).status_code == 422
    assert client.patch("/api/assist/rows/999999", json={"proposal": builtin()}).status_code == 404
    rows[0].status = "checking"
    db_session.commit()
    r = client.patch(f"/api/assist/rows/{rows[0].id}", json={"proposal": builtin()})
    assert r.status_code == 409


def test_retry_requeues_row_and_batch(client, db_session, claude_key):
    b, rows = make_batch(db_session, ["A", "B"], status="stopped",
                         budget_usd=Decimal("0.30"), cost_usd=Decimal("0.40"))
    rows[0].status, rows[0].error = "skipped_budget", "Not checked (budget)"
    rows[1].status, rows[1].added_at = "ready", datetime.now(timezone.utc)
    db_session.commit()
    r = client.post(f"/api/assist/rows/{rows[0].id}/retry")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "queued"
    db_session.expire_all()
    batch = db_session.get(AssistBatch, b.id)
    assert batch.status == "queued" and batch.finished_at is None
    # room for the retried row: budget above the spend by 2 x one row's estimate
    assert float(batch.budget_usd) == pytest.approx(0.40 + 2 * batches.ROW_ESTIMATE_USD)
    assert client.post(f"/api/assist/rows/{rows[1].id}/retry").status_code == 409  # added


def test_retry_three_skipped_rows_all_run(client, db_session, session_factory, serial,
                                         claude_key, fake, series_ok, fred_ready):
    """Each retried row adds room to the budget, not just the first (review I1)."""
    b, rows = make_batch(db_session, [f"K{n}" for n in range(5)], status="stopped",
                         budget_usd=Decimal("0.30"), cost_usd=Decimal("0.40"),
                         error="batch budget reached")
    for r in rows[:2]:
        r.status = "ready"
    for r in rows[2:]:
        r.status, r.error = "skipped_budget", "Not checked (budget)"
    db_session.commit()
    for r in rows[2:]:
        assert client.post(f"/api/assist/rows/{r.id}/retry").status_code == 200
    db_session.expire_all()
    assert float(db_session.get(AssistBatch, b.id).budget_usd) == pytest.approx(
        0.40 + 3 * 2 * batches.ROW_ESTIMATE_USD)
    fake([costly_propose(**builtin()) for _ in range(3)])
    assert batches.poll_assist_once(session_factory) == 1
    db_session.expire_all()
    assert [db_session.get(AssistRow, r.id).status for r in rows[2:]] == ["ready"] * 3
    assert db_session.get(AssistBatch, b.id).status == "done"


def test_retry_cap_covers_every_queued_row(client, db_session, claude_key):
    get_settings_row(db_session).monthly_cap_usd = Decimal("1.00")
    db_session.add(AssistUsage(kind="advice", cost_usd=Decimal("0.75")))  # 0.25 left
    b, rows = make_batch(db_session, ["A", "B"], status="stopped", budget_usd=Decimal("0.30"),
                         cost_usd=Decimal("0.30"))
    for r in rows:
        r.status = "skipped_budget"
    db_session.commit()
    assert client.post(f"/api/assist/rows/{rows[0].id}/retry").status_code == 200  # 0.15
    r = client.post(f"/api/assist/rows/{rows[1].id}/retry")  # needs 0.30 for 2 rows
    assert r.status_code == 402 and r.json()["detail"] == "monthly Claude cap reached"
    db_session.expire_all()
    assert db_session.get(AssistRow, rows[1].id).status == "skipped_budget"


def test_patch_row_in_active_batch(client, db_session, session_factory, serial, claude_key,
                                   fake, series_ok, fred_ready):
    """An edited queued row is ready at once; the running batch does not re-run it."""
    b, rows = make_batch(db_session, ["A", "B"], status="running", budget_usd=Decimal("1"))
    r = client.patch(f"/api/assist/rows/{rows[1].id}", json={"proposal": builtin("UNRATE")})
    assert r.status_code == 200 and r.json()["status"] == "ready"
    c = fake([propose(**builtin())])  # one response: only row A runs
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    assert len(c.messages.calls) == 1
    assert db_session.get(AssistRow, rows[1].id).proposal["series_id"] == "UNRATE"
    assert db_session.get(AssistBatch, b.id).status == "done"


def test_retry_needs_ready_assistant_and_free_slot(client, db_session, claude_key):
    other, _ = make_batch(db_session, ["X"], status="running")
    b, rows = make_batch(db_session, ["A"], status="done")
    rows[0].status = "error"
    db_session.commit()
    r = client.post(f"/api/assist/rows/{rows[0].id}/retry")
    assert r.status_code == 409 and r.json()["detail"] == "a batch is already running"
    db_session.expire_all()
    assert db_session.get(AssistRow, rows[0].id).status == "error"


# --- adding -------------------------------------------------------------------------

def add(client, batch, rows):
    r = client.post(f"/api/assist/batches/{batch.id}/add", json={"row_ids": [x.id for x in rows]})
    assert r.status_code == 200, r.text
    return r.json()


def test_add_builtin_appends_series_once(client, db_session):
    from app.connectors.fred import Fred
    src = fred_source(db_session, config={"series": ["GDP"]})
    b, _ = make_batch(db_session, [], status="done")
    r1 = ready_row(db_session, b, builtin("UNRATE"))
    r2 = ready_row(db_session, b, builtin("UNRATE"), kpi_name="Unemployment")
    r3 = ready_row(db_session, b, builtin("GDP"))  # already listed
    out = add(client, b, [r1, r2, r3])
    assert out == {"added": [r1.id, r2.id, r3.id], "skipped": []}
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series"] == ["GDP", "UNRATE"]
    assert db_session.get(AssistRow, r1.id).added_at is not None
    assert Fred.DEFAULT_SERIES  # sanity: the defaults are used when no list is stored


def test_add_builtin_starts_from_defaults_and_creates_disabled_source(client, db_session):
    from app.connectors.fred import Fred
    b, _ = make_batch(db_session, [], status="done")
    assert "ZZTEST1" not in Fred.DEFAULT_SERIES
    r1 = ready_row(db_session, b, builtin("ZZTEST1"), status="attention", attention=["needs key"])
    assert add(client, b, [r1])["added"] == [r1.id]
    src = db_session.scalar(select(Source).where(Source.slug == "fred"))
    assert src.enabled is False  # needs the owner's key: created disabled, never enabled
    assert src.config["series"] == [*Fred.DEFAULT_SERIES, "ZZTEST1"]


def test_add_builtin_supersedes_held_run(client, db_session):
    src = fred_source(db_session, config={"series": ["GDP"]})
    held = Run(source_id=src.id, status="suspect_pending")
    db_session.add(held)
    db_session.commit()
    b, _ = make_batch(db_session, [], status="done")
    add(client, b, [ready_row(db_session, b, builtin("UNRATE"))])
    db_session.expire_all()
    assert db_session.get(Run, held.id).status == "superseded"


def test_add_custom_creates_kpi_and_groups_same_source(client, db_session):
    b, _ = make_batch(db_session, [], status="done")
    r1 = ready_row(db_session, b, custom("https://stats.example.org/cpi", kpi_name="CPI"),
                   source_name="Stats Office")
    r2 = ready_row(db_session, b, custom("https://stats.example.org/gdp", kpi_name="GDP",
                                         page_kind="api", selector=None),
                   source_name="stats office")
    out = add(client, b, [r1, r2])
    assert out == {"added": [r1.id, r2.id], "skipped": []}
    srcs = db_session.scalars(select(Source).where(Source.area == "custom")).all()
    assert [s.name for s in srcs] == ["Stats Office"]
    ts = db_session.scalars(select(WatchTarget).where(WatchTarget.source_id == srcs[0].id)
                            .order_by(WatchTarget.id)).all()
    assert [(t.kpi_name, t.url, t.kind, t.needs_baseline) for t in ts] == [
        ("CPI", "https://stats.example.org/cpi", "auto", True),
        ("GDP", "https://stats.example.org/gdp", "api", True)]


def test_add_custom_name_clash_reports_409_reason(client, db_session):
    b, _ = make_batch(db_session, [], status="done")
    r1 = ready_row(db_session, b, custom("https://stats.example.org/a", kpi_name="CPI"))
    r2 = ready_row(db_session, b, custom("https://stats.example.org/b", kpi_name="cpi"))
    out = add(client, b, [r1, r2])
    assert out["added"] == [r1.id]
    assert out["skipped"] == [{"id": r2.id,
                               "reason": "a KPI with this name already exists in this source"}]
    db_session.expire_all()
    r2 = db_session.get(AssistRow, r2.id)
    assert r2.added_at is None and r2.status == "ready"


def test_add_is_idempotent(client, db_session):
    b, _ = make_batch(db_session, [], status="done")
    r1 = ready_row(db_session, b, custom())
    assert add(client, b, [r1])["added"] == [r1.id]
    out = add(client, b, [r1])
    assert out == {"added": [], "skipped": [{"id": r1.id, "reason": "already added"}]}
    assert db_session.scalar(select(WatchTarget.id).where(WatchTarget.kpi_name == "CPI"))


def test_add_covered_not_addable(client, db_session):
    b, _ = make_batch(db_session, [], status="done")
    cov = ready_row(db_session, b, {**builtin(), "kind": "covered", "source_slug": "imf-weo",
                                    "indicator": "NGDP"}, status="covered")
    none = ready_row(db_session, b, {**builtin(), "kind": "none"}, status="not_found")
    # a hand-edited row: status ready but kind covered is still not addable
    odd = ready_row(db_session, b, {**builtin(), "kind": "covered"}, status="ready")
    out = add(client, b, [cov, none, odd])
    assert out["added"] == []
    assert {s["id"]: s["reason"] for s in out["skipped"]} == {
        cov.id: "not addable", none.id: "not addable", odd.id: "not addable"}


def test_add_failed_test_not_addable(client, db_session):
    """attention because the check failed (no downgrade reasons) is not addable: edit it."""
    b, _ = make_batch(db_session, [], status="done")
    failed = ready_row(db_session, b, custom(), status="attention", attention=[])
    out = add(client, b, [failed])
    assert out["skipped"] == [{"id": failed.id, "reason": "the test failed: edit and re-test"}]


def test_add_never_adds_internal_url(client, db_session):
    b, _ = make_batch(db_session, [], status="done")
    bad = ready_row(db_session, b, custom("http://127.0.0.1/x"))  # e.g. a tampered row
    out = add(client, b, [bad])
    assert out["skipped"] == [{"id": bad.id, "reason": "destination not allowed"}]
    assert db_session.scalar(select(WatchTarget.id)) is None


def test_add_refuses_row_changed_meanwhile(db_session, session_factory):
    """add_rows re-reads each row FOR UPDATE: an edit since it was read is not added."""
    b, _ = make_batch(db_session, [], status="done")
    r1 = ready_row(db_session, b, custom("https://stats.example.org/a"))
    db_session.get(AssistRow, r1.id).proposal  # loaded: this session now holds the old one
    with session_factory() as s:  # the owner edits the row in another request
        s.get(AssistRow, r1.id).proposal = custom("https://stats.example.org/b")
        s.commit()
    out = batches.add_rows(db_session, b.id, [r1.id])
    assert out == {"added": [], "skipped": [{"id": r1.id, "reason": "this row changed meanwhile"}]}
    assert db_session.scalar(select(WatchTarget.id)) is None


def test_add_refuses_row_retried_meanwhile(db_session, session_factory):
    b, _ = make_batch(db_session, [], status="done")
    r1 = ready_row(db_session, b, builtin("UNRATE"))
    fred_source(db_session, config={"series": ["GDP"]})
    db_session.get(AssistRow, r1.id).status
    with session_factory() as s:
        s.get(AssistRow, r1.id).status = "queued"
        s.commit()
    out = batches.add_rows(db_session, b.id, [r1.id])
    assert out["skipped"] == [{"id": r1.id, "reason": "not addable"}]
    assert db_session.scalar(select(Source.config).where(Source.slug == "fred"))["series"] == ["GDP"]


def test_add_busy_source_reports_409_reason(client, db_session, held_lock):
    src = fred_source(db_session, config={"series": ["GDP"]})
    b, _ = make_batch(db_session, [], status="done")
    r1 = ready_row(db_session, b, builtin("UNRATE"))
    held_lock(src.id)
    out = add(client, b, [r1])
    assert out["added"] == []
    assert out["skipped"] == [{"id": r1.id, "reason": batches.BUSY}]
    db_session.expire_all()
    assert db_session.get(Source, src.id).config["series"] == ["GDP"]


def test_add_other_batch_row_skipped(client, db_session):
    b1, _ = make_batch(db_session, [], status="done")
    b2, _ = make_batch(db_session, [], status="done")
    r = ready_row(db_session, b2, custom())
    out = add(client, b1, [r])
    assert out["skipped"] == [{"id": r.id, "reason": "not in this batch"}]
    assert client.post("/api/assist/batches/999999/add", json={"row_ids": [1]}).status_code == 404


# --- parse endpoint and CSRF -------------------------------------------------------

def test_parse_endpoint_text_and_file(client):
    r = client.post("/api/assist/parse", json={"text": "GDP, current prices, IMF\nbad"})
    assert r.status_code == 200
    d = r.json()
    assert d["rows"] == [{"kpi_name": "GDP, current prices", "source_name": "IMF", "notes": None}]
    assert d["invalid"][0]["line"] == 2
    files = {"file": ("k.csv", b"KPI name,Source name\nCPI,FRED\n", "text/csv")}
    r = client.post("/api/assist/parse", files=files)
    assert r.status_code == 200 and r.json()["rows"][0]["kpi_name"] == "CPI"
    many = "\n".join(f"K{n}, IMF" for n in range(201))
    r = client.post("/api/assist/parse", json={"text": many})
    assert r.status_code == 422 and r.json()["detail"] == "split into batches of 200"
    assert client.post("/api/assist/parse", json={}).status_code == 422
    files = {"file": ("k.pdf", b"x", "application/pdf")}
    assert client.post("/api/assist/parse", files=files).status_code == 422


def test_parse_endpoint_refuses_oversized(client, monkeypatch):
    from app.api import routes_assist
    monkeypatch.setattr(routes_assist, "MAX_UPLOAD", 100)
    monkeypatch.setattr(routes_assist, "MULTIPART_OVERHEAD", 0)
    files = {"file": ("k.csv", b"KPI name,Source name\n" + b"x" * 200, "text/csv")}
    r = client.post("/api/assist/parse", files=files)
    assert r.status_code == 413 and r.json()["detail"] == "file too large (max 2 MB)"
    monkeypatch.setattr(routes_assist, "MAX_JSON_BODY", 50)
    r = client.post("/api/assist/parse", json={"text": "x" * 100})
    assert r.status_code == 413
    monkeypatch.setattr(routes_assist, "MAX_JSON_BODY", 10_000)
    monkeypatch.setattr(routes_assist, "MAX_PARSE_TEXT", 50)
    r = client.post("/api/assist/parse", json={"text": "x" * 100})
    assert r.status_code == 413 and r.json()["detail"].startswith("text too long")


def test_endpoints_need_csrf(client, db_session):
    b, rows = make_batch(db_session, ["CPI"], status="done")
    calls = [
        ("post", "/api/assist/parse", {"json": {"text": "a, b"}}),
        ("post", "/api/assist/batches", {"json": {"rows": [{"kpi_name": "a", "source_name": "b"}]}}),
        ("post", f"/api/assist/batches/{b.id}/start", {}),
        ("post", f"/api/assist/batches/{b.id}/add", {"json": {"row_ids": [rows[0].id]}}),
        ("patch", f"/api/assist/rows/{rows[0].id}", {"json": {"proposal": builtin()}}),
        ("post", f"/api/assist/rows/{rows[0].id}/retry", {}),
    ]
    for method, url, kw in calls:
        r = getattr(client, method)(url, headers={"X-Requested-With": ""}, **kw)
        assert r.status_code == 403, (method, url)


# --- final polish: the Claude key's last use ---------------------------------------

def test_run_batch_marks_the_claude_key_used_once(serial, db_session, session_factory,
                                                  claude_key, fake, series_ok, fred_ready,
                                                  monkeypatch):
    db_session.execute(update(Credential).where(Credential.id == claude_key.id)
                       .values(last_error="key rejected", last_used_at=None))
    db_session.commit()
    real = creds.mark_used
    calls = []
    monkeypatch.setattr(creds, "mark_used",
                        lambda s, cid, err: calls.append((cid, err)) or real(s, cid, err))
    b, _ = make_batch(db_session, ["CPI", "Nothing"], status="running", budget_usd=Decimal("1"))
    fake([propose(**builtin()), propose(kind="none", notes="no source")])
    batches.run_batch(session_factory, b.id)
    assert calls == [(claude_key.id, None)]
    db_session.expire_all()
    key = db_session.get(Credential, claude_key.id)
    assert key.last_used_at is not None and key.last_error is None


def test_run_batch_without_an_answer_does_not_mark_the_key(serial, db_session, session_factory,
                                                          claude_key, fake, monkeypatch):
    import anthropic
    calls = []
    monkeypatch.setattr(creds, "mark_used", lambda s, cid, err: calls.append((cid, err)))
    b, _ = make_batch(db_session, ["A"], status="running", budget_usd=Decimal("1"))
    fake([api_error(anthropic.BadRequestError, 400)])
    batches.run_batch(session_factory, b.id)
    assert calls == []


def test_key_rejected_after_an_answer_keeps_the_error(serial, db_session, session_factory,
                                                      claude_key, fake, series_ok, fred_ready):
    import anthropic
    b, _ = make_batch(db_session, ["CPI", "B"], status="running", budget_usd=Decimal("10"))
    fake([propose(**builtin()), api_error(anthropic.AuthenticationError, 401)])
    batches.run_batch(session_factory, b.id)
    db_session.expire_all()
    assert db_session.get(Credential, claude_key.id).last_error == "key rejected"
