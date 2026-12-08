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
