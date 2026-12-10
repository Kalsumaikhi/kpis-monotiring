from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import pytest
from cryptography.fernet import Fernet

from app.api import deps
from app.api.main import create_app
from app.assist import client as aclient
from app.config import get_settings
from app.models import AssistantSettings, AssistUsage
from tests.conftest import api_client

AUTH = ("anyone", "secret")
SECRET = "sk-ant-test-secret-123"
BAD_KEY = "the Claude key must be a header key x-api-key for api.anthropic.com"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())


@pytest.fixture
def client(db_session, session_factory, monkeypatch):
    monkeypatch.setattr(get_settings(), "dashboard_password", "secret")
    app = create_app()
    app.dependency_overrides[deps.get_session] = lambda: db_session
    app.dependency_overrides[deps.get_session_factory] = lambda: session_factory
    c = api_client(app)
    c.auth = AUTH
    return c


def make_key(client, **kw):
    body = {"name": "Claude", "kind": "header", "header_name": "x-api-key", "secret": SECRET}
    body.update(kw)
    r = client.post("/api/credentials", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_get_defaults(client):
    r = client.get("/api/assistant")
    assert r.status_code == 200
    d = r.json()
    assert d["model"] == "claude-opus-5-5"
    assert d["web_search"] is True
    assert d["monthly_cap_usd"] == 20
    assert d["ready"] is False and d["reason"] == "no_key"
    assert d["credential_id"] is None and d["key_name"] is None
    assert d["models"] == list(aclient.MODELS)
    assert d["month_spend_usd"] == 0


def test_put_valid_key_makes_ready(client, db_session):
    cid = make_key(client, header_name="X-Api-Key")  # header name is case-insensitive
    r = client.put("/api/assistant", json={"credential_id": cid, "model": "claude-sonnet-5-5",
                                           "web_search": False, "monthly_cap_usd": 5})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ready"] is True and d["reason"] is None
    assert d["key_name"] == "Claude" and d["credential_id"] == cid
    assert d["model"] == "claude-sonnet-5-5" and d["web_search"] is False
    assert d["monthly_cap_usd"] == 5
    assert SECRET not in r.text
    assert client.get("/api/assistant").json()["ready"] is True

    c = aclient.make_client(db_session)
    assert isinstance(c, anthropic.Anthropic)
    assert c.api_key == SECRET
    assert str(c.base_url).rstrip("/") == "https://api.anthropic.com"


def test_put_without_csrf_header_403(client):
    r = client.put("/api/assistant", json={"model": "claude-opus-5-5"},
                   headers={"X-Requested-With": ""})
    assert r.status_code == 403


def test_put_wrong_header_422(client):
    qid = make_key(client, name="Q", kind="query", param_name="api_key", header_name=None)
    r = client.put("/api/assistant", json={"credential_id": qid})
    assert r.status_code == 422 and r.json()["detail"] == BAD_KEY
    hid = make_key(client, name="H", header_name="Authorization")
    r = client.put("/api/assistant", json={"credential_id": hid})
    assert r.status_code == 422 and r.json()["detail"] == BAD_KEY
    assert client.get("/api/assistant").json()["credential_id"] is None


def test_put_unknown_credential_404(client):
    r = client.put("/api/assistant", json={"credential_id": 999999})
    assert r.status_code == 404


def test_put_unknown_model_422(client):
    r = client.put("/api/assistant", json={"model": "gpt-4"})
    assert r.status_code == 422
    assert client.get("/api/assistant").json()["model"] == "claude-opus-5-5"


def test_put_negative_cap_422(client):
    r = client.put("/api/assistant", json={"monthly_cap_usd": -1})
    assert r.status_code == 422
    r = client.put("/api/assistant", json={"monthly_cap_usd": 0})
    assert r.status_code == 200 and r.json()["monthly_cap_usd"] == 0


def test_put_cap_rounding_to_zero_422(client):
    for cap in (0.001, 0.004):
        r = client.put("/api/assistant", json={"monthly_cap_usd": cap})
        assert r.status_code == 422, cap
    r = client.put("/api/assistant", json={"monthly_cap_usd": 0.01})
    assert r.status_code == 200 and r.json()["monthly_cap_usd"] == 0.01


@pytest.mark.parametrize("cid", [0, -1, 2**63, 10**30])
def test_put_out_of_range_credential_id_422(client, cid):
    r = client.put("/api/assistant", json={"credential_id": cid})
    assert r.status_code == 422


def test_make_client_ignores_base_url_env(client, db_session, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.example")
    cid = make_key(client)
    client.put("/api/assistant", json={"credential_id": cid})
    c = aclient.make_client(db_session)
    assert str(c.base_url).rstrip("/") == "https://api.anthropic.com"
    assert "evil" not in str(c.base_url)


def test_put_null_credential_unsets(client):
    cid = make_key(client)
    client.put("/api/assistant", json={"credential_id": cid})
    r = client.put("/api/assistant", json={"credential_id": None})
    assert r.status_code == 200 and r.json()["credential_id"] is None
    assert r.json()["reason"] == "no_key"


def test_key_changed_to_wrong_kind_is_not_ready(client, db_session):
    cid = make_key(client)
    client.put("/api/assistant", json={"credential_id": cid})
    r = client.patch(f"/api/credentials/{cid}", json={"header_name": "Authorization"})
    assert r.status_code == 200
    d = client.get("/api/assistant").json()
    assert d["ready"] is False and d["reason"] == "bad_key_kind"
    with pytest.raises(aclient.AssistUnavailable) as e:
        aclient.make_client(db_session)
    assert e.value.reason == "bad_key_kind"


def test_make_client_no_key(db_session):
    with pytest.raises(aclient.AssistUnavailable) as e:
        aclient.make_client(db_session)
    assert e.value.reason == "no_key"
    assert aclient.client_factory is aclient.make_client


def test_cost_and_month_spend(db_session):
    assert aclient.cost("claude-opus-5-5", 1_000_000, 100_000, 2) == pytest.approx(4.0 + 2.0 + 0.02)
    assert aclient.cost("claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.6)
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    db_session.add_all([
        AssistUsage(at=datetime(2026, 11, 30, 23, tzinfo=timezone.utc), kind="batch",
                    cost_usd=Decimal("3.5"), input_tokens=1, output_tokens=1),
        AssistUsage(at=datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc), kind="advice",
                    cost_usd=Decimal("1.25"), input_tokens=1, output_tokens=1),
    ])
    db_session.flush()
    assert aclient.month_spend(db_session, now=now) == pytest.approx(1.25)


def _usage(at, amount):
    return AssistUsage(at=at, kind="batch", cost_usd=Decimal(amount), input_tokens=1,
                       output_tokens=1)


def test_month_spend_includes_exact_midnight(db_session):
    db_session.add_all([
        _usage(datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc), "2"),
        _usage(datetime(2026, 11, 30, 23, 59, 59, 999999, tzinfo=timezone.utc), "7"),
    ])
    db_session.flush()
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert aclient.month_spend(db_session, now=now) == pytest.approx(2)
    assert aclient._month_start(now) == datetime(2026, 12, 1, tzinfo=timezone.utc)


def test_month_start_uses_utc_for_offset_now(db_session):
    from datetime import timedelta
    # 1 Dec 05:00 at UTC+10 is still 30 Nov in UTC: the month is November.
    now = datetime(2026, 12, 1, 5, tzinfo=timezone(timedelta(hours=10)))
    assert aclient._month_start(now) == datetime(2026, 11, 1, tzinfo=timezone.utc)
    db_session.add(_usage(datetime(2026, 11, 15, tzinfo=timezone.utc), "3"))
    db_session.flush()
    assert aclient.month_spend(db_session, now=now) == pytest.approx(3)


def test_month_start_naive_now_is_utc():
    assert (aclient._month_start(datetime(2026, 12, 1, 0, 30))
            == datetime(2026, 12, 1, tzinfo=timezone.utc))


def test_record_usage_and_cap_left(db_session):
    usage = SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000,
                            server_tool_use=SimpleNamespace(web_search_requests=3))
    c = aclient.record_usage(db_session, "batch", "claude-opus-5-5", usage)
    assert c == pytest.approx(6.03)
    row = db_session.query(AssistUsage).one()
    assert row.kind == "batch" and row.input_tokens == 1_000_000 and row.output_tokens == 100_000
    # no server_tool_use attribute at all
    aclient.record_usage(db_session, "advice", "claude-opus-5-5",
                         SimpleNamespace(input_tokens=0, output_tokens=0, server_tool_use=None))
    assert aclient.cap_left(db_session) == pytest.approx(20 - 6.03)
    aclient.get_settings_row(db_session).monthly_cap_usd = Decimal("0")
    db_session.flush()
    assert aclient.cap_left(db_session) is None
    aclient.get_settings_row(db_session).monthly_cap_usd = Decimal("5")
    db_session.flush()
    assert aclient.cap_left(db_session) == 0


def test_get_settings_row_singleton(db_session):
    a = aclient.get_settings_row(db_session)
    b = aclient.get_settings_row(db_session)
    assert a.id == b.id == 1
    assert db_session.query(AssistantSettings).count() == 1


def test_deleting_key_unsets_setting(client, db_session):
    cid = make_key(client)
    client.put("/api/assistant", json={"credential_id": cid})
    r = client.delete(f"/api/credentials/{cid}")
    assert r.status_code == 204
    d = client.get("/api/assistant").json()
    assert d["credential_id"] is None and d["ready"] is False and d["reason"] == "no_key"


def test_one_active_batch_enforced_by_db(db_session):
    from sqlalchemy.exc import IntegrityError
    from app.models import AssistBatch

    db_session.add_all([AssistBatch(status="done"), AssistBatch(status="queued")])
    db_session.flush()
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(AssistBatch(status="running"))
            db_session.flush()


def test_migration_0013_downgrade_and_upgrade(db_session):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from tests.test_schema_plan2 import _load_migration

    mod = _load_migration("0013_assistant.py", "m0013")
    has = text("SELECT count(*) FROM information_schema.tables WHERE table_name IN "
               "('assistant_settings', 'assist_batches', 'assist_rows', 'assist_usage')")
    with Operations.context(MigrationContext.configure(db_session.connection())):
        mod.downgrade()
        assert db_session.execute(has).scalar() == 0
        mod.upgrade()
        assert db_session.execute(has).scalar() == 4


def test_cost_prices_cache_reads_and_writes():
    # Opus 5.5: input $4/MTok, cache read 0.05x ($0.20), 5-minute write 1.25x ($5), 1h 2x ($8)
    assert aclient.cost("claude-opus-5-5", 0, 0, cache_read=1_000_000) == pytest.approx(0.20)
    assert aclient.cost("claude-opus-5-5", 0, 0, cache_write=1_000_000) == pytest.approx(5.0)
    assert aclient.cost("claude-opus-5-5", 0, 0, cache_write_1h=1_000_000) == pytest.approx(8.0)
    assert aclient.cost("claude-sonnet-5-5", 0, 0, cache_read=1_000_000) == pytest.approx(0.10)
    assert aclient.cost("claude-haiku-5-5", 0, 0, cache_read=1_000_000) == pytest.approx(0.01)
    # an unknown model is priced at the highest rates, cache included
    assert aclient.cost("x", 0, 0, cache_read=1_000_000) == pytest.approx(0.20)


def test_record_usage_prices_cached_tokens(db_session):
    usage = SimpleNamespace(
        input_tokens=100_000, output_tokens=10_000, cache_read_input_tokens=1_000_000,
        cache_creation_input_tokens=200_000,
        cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=150_000,
                                       ephemeral_1h_input_tokens=50_000),
        server_tool_use=None)
    c = aclient.record_usage(db_session, "batch", "claude-opus-5-5", usage)
    expected = 0.4 + 0.2 + 0.20 + 0.15 * 5.0 + 0.05 * 8.0
    assert c == pytest.approx(expected)
    row = db_session.query(AssistUsage).one()
    assert row.input_tokens == 1_300_000  # every input token, cached or not
    # without the TTL breakdown every write is priced as a 5-minute write
    del usage.cache_creation
    assert aclient.record_usage(db_session, "batch", "claude-opus-5-5", usage) == pytest.approx(
        0.4 + 0.2 + 0.20 + 0.2 * 5.0)


# --- final polish: month tokens, web search unavailable --------------------------

def test_get_reports_month_tokens(client, db_session):
    now = datetime.now(timezone.utc)
    last_month = aclient._month_start(now).replace(year=now.year - 1)
    db_session.add_all([
        AssistUsage(at=now, kind="batch", cost_usd=Decimal("1"), input_tokens=1200,
                    output_tokens=300),
        AssistUsage(at=now, kind="advice", cost_usd=Decimal("0.5"), input_tokens=800,
                    output_tokens=50),
        AssistUsage(at=last_month, kind="batch", cost_usd=Decimal("9"), input_tokens=99_999,
                    output_tokens=99_999),
    ])
    db_session.flush()
    d = client.get("/api/assistant").json()
    assert d["month_input_tokens"] == 2000 and d["month_output_tokens"] == 350
    assert d["month_spend_usd"] == pytest.approx(1.5)
    assert aclient.month_usage(db_session) == (pytest.approx(1.5), 2000, 350)


def test_month_tokens_zero_by_default(client):
    d = client.get("/api/assistant").json()
    assert d["month_input_tokens"] == 0 and d["month_output_tokens"] == 0
    assert d["web_search_unavailable_at"] is None


def _flag(db_session, on: bool):
    s = aclient.get_settings_row(db_session)
    s.web_search_unavailable_at = datetime.now(timezone.utc) if on else None
    db_session.flush()


def test_web_search_unavailable_shown_and_cleared_by_toggle(client, db_session):
    _flag(db_session, True)
    assert client.get("/api/assistant").json()["web_search_unavailable_at"] is not None
    # saving other settings (or the same web_search value) keeps it
    r = client.put("/api/assistant", json={"web_search": True, "monthly_cap_usd": 5})
    assert r.json()["web_search_unavailable_at"] is not None
    r = client.put("/api/assistant", json={"web_search": False})
    assert r.json()["web_search_unavailable_at"] is None
    _flag(db_session, True)
    r = client.put("/api/assistant", json={"web_search": True})
    assert r.json()["web_search_unavailable_at"] is None


def test_web_search_unavailable_cleared_by_another_key(client, db_session):
    cid = make_key(client)
    client.put("/api/assistant", json={"credential_id": cid})
    _flag(db_session, True)
    assert client.put("/api/assistant", json={"credential_id": cid}).json()[
        "web_search_unavailable_at"] is not None
    other = make_key(client, name="Claude 2")
    r = client.put("/api/assistant", json={"credential_id": other})
    assert r.json()["web_search_unavailable_at"] is None


def test_migration_0015_downgrade_and_upgrade(db_session):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from tests.test_schema_plan2 import _load_migration

    mod = _load_migration("0015_web_search_unavailable.py", "m0015")
    has = text("SELECT count(*) FROM information_schema.columns WHERE table_name = "
               "'assistant_settings' AND column_name = 'web_search_unavailable_at'")
    with Operations.context(MigrationContext.configure(db_session.connection())):
        mod.downgrade()
        assert db_session.execute(has).scalar() == 0
        mod.upgrade()
        assert db_session.execute(has).scalar() == 1


def test_models_match_migrations(db_session):
    """`alembic check` is clean: the models (one-active-batch index included) match head."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from app.models import Base

    ctx = MigrationContext.configure(db_session.connection())
    assert compare_metadata(ctx, Base.metadata) == []
