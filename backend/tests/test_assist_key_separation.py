"""The Claude key is kept apart from the keys sources and custom KPIs send (final polish)."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app import credentials as creds
from app.api import deps
from app.api.main import create_app
from app.assist import client as aclient
from app.config import get_settings
from app.models import AssistantSettings, Credential, Source, WatchTarget
from tests.conftest import api_client

AUTH = ("anyone", "secret")
IN_USE = "this key is used by sources or KPIs; add a separate key for Claude"
CLAUDE_KEY = "this is the Claude key; it is only sent to api.anthropic.com"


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


def mk_key(db_session, name="Claude"):
    row = Credential(name=name, kind="header", header_name="x-api-key",
                     secret_enc=creds.encrypt(f"sk-ant-{name}-0123456789"))
    db_session.add(row)
    db_session.flush()
    return row


def mk_source(db_session, slug="fake", credential_id=None):
    src = Source(slug=slug, name=slug.title(), area="test", access="api",
                 credential_id=credential_id)
    db_session.add(src)
    db_session.flush()
    return src


def no_settings_row(db_session) -> bool:
    db_session.expire_all()
    return db_session.scalar(select(AssistantSettings.id)) is None


# --- PUT /api/assistant refuses a key a source or KPI uses -----------------------

def test_put_refuses_key_used_by_a_source(client, db_session):
    key = mk_key(db_session)
    mk_source(db_session, credential_id=key.id)
    r = client.put("/api/assistant", json={"credential_id": key.id})
    assert r.status_code == 409 and r.json()["detail"] == IN_USE
    assert client.get("/api/assistant").json()["credential_id"] is None


def test_put_refuses_key_used_by_a_custom_kpi(client, db_session):
    key = mk_key(db_session)
    src = Source(slug="site", name="Site", area="custom", access="watch")
    db_session.add(src)
    db_session.flush()
    db_session.add(WatchTarget(source_id=src.id, kpi_name="Price", url="https://x.org/p",
                               credential_id=key.id))
    db_session.flush()
    r = client.put("/api/assistant", json={"credential_id": key.id})
    assert r.status_code == 409 and r.json()["detail"] == IN_USE


def test_put_accepts_an_unused_key(client, db_session):
    other = mk_key(db_session, "Other")
    mk_source(db_session, credential_id=other.id)
    key = mk_key(db_session)
    r = client.put("/api/assistant", json={"credential_id": key.id})
    assert r.status_code == 200 and r.json()["credential_id"] == key.id


# --- sources and custom KPIs refuse the Claude key --------------------------------

@pytest.fixture
def claude(client, db_session):
    key = mk_key(db_session)
    assert client.put("/api/assistant", json={"credential_id": key.id}).status_code == 200
    return key


def test_source_patch_refuses_the_claude_key(client, db_session, claude):
    src = mk_source(db_session)
    r = client.patch(f"/api/sources/{src.slug}", json={"credential_id": claude.id})
    assert r.status_code == 422 and r.json()["detail"] == CLAUDE_KEY
    db_session.expire_all()
    assert db_session.get(Source, src.id).credential_id is None


def test_custom_kpi_create_refuses_the_claude_key(client, claude):
    r = client.post("/api/custom-sources", json={
        "source_name": "Site", "kpi_name": "Price", "url": "https://x.org/p",
        "credential_id": claude.id})
    assert r.status_code == 422 and r.json()["detail"] == CLAUDE_KEY


def test_custom_kpi_patch_refuses_the_claude_key(client, db_session, claude):
    r = client.post("/api/custom-sources", json={
        "source_name": "Site", "kpi_name": "Price", "url": "https://x.org/p"})
    assert r.status_code == 201, r.text
    tid = db_session.scalar(select(WatchTarget.id).where(WatchTarget.kpi_name == "Price"))
    r = client.patch(f"/api/watch-targets/{tid}", json={"credential_id": claude.id})
    assert r.status_code == 422 and r.json()["detail"] == CLAUDE_KEY


def test_link_test_refuses_the_claude_key(client, claude):
    r = client.post("/api/watch-targets/test",
                    json={"url": "https://x.org/p", "credential_id": claude.id})
    assert r.status_code == 422 and r.json()["detail"] == CLAUDE_KEY


def test_import_preview_marks_the_claude_key_invalid(client, claude):
    csv = b"Source name,KPI name,Link,Key name\nSite,Price,https://x.org/p,Claude\n"
    r = client.post("/api/watch-targets/import/preview",
                    files={"file": ("kpis.csv", csv, "text/csv")})
    assert r.status_code == 200, r.text
    (row,) = r.json()["rows"]
    assert row["status"] == "invalid" and row["error"] == CLAUDE_KEY


def test_other_keys_still_work_and_no_settings_row_is_created(client, db_session):
    key = mk_key(db_session, "Site key")
    src = mk_source(db_session)
    assert no_settings_row(db_session)
    r = client.patch(f"/api/sources/{src.slug}", json={"credential_id": key.id})
    assert r.status_code == 200, r.text
    r = client.post("/api/custom-sources", json={
        "source_name": "Site", "kpi_name": "Price", "url": "https://x.org/p",
        "credential_id": key.id})
    assert r.status_code == 201, r.text
    assert no_settings_row(db_session)
    assert aclient.claude_key_id(db_session) is None
