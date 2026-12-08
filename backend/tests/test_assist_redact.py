from urllib.parse import quote_plus

import pytest
from cryptography.fernet import Fernet

from app import credentials as creds
from app.assist.redact import assist_redact
from app.models import Credential

SECRET = "s3cret/value+key"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())


def store(session, name, kind="header", secret=SECRET, **kw):
    row = Credential(name=name, kind=kind, secret_enc=creds.encrypt(secret), **kw)
    session.add(row)
    session.flush()
    return row


def test_scrubs_stored_secret(db_session):
    store(db_session, "A", header_name="X-Key")
    store(db_session, "L", kind="login", secret="login-pass-word", login_url="https://x.org/in",
          username="me")
    text = f"key {SECRET} url ?k={quote_plus(SECRET)} pw login-pass-word end"
    out = assist_redact(db_session, text)
    assert SECRET not in out and quote_plus(SECRET) not in out
    assert "login-pass-word" not in out
    assert out.startswith("key ") and out.endswith(" end")


def test_scrubs_basic_token(db_session):
    store(db_session, "B", kind="basic", secret="basic-pass-1", username="user")
    token = creds._basic_token(creds.load(db_session, db_session.query(Credential).one().id))
    out = assist_redact(db_session, f"Authorization: Basic {token}")
    assert token not in out


def test_strips_query_secret(db_session):
    assert (assist_redact(db_session, "https://x.org/a?api_key=abc&q=1")
            == "https://x.org/a?api_key=REDACTED&q=1")
    out = assist_redact(db_session, 'see "https://x.org/b?q=1&TOKEN=zz9#f" and '
                                    "https://y.org/?Signature=x%2Fy&amp;sig=1 monkey=keep")
    assert out == ('see "https://x.org/b?q=1&TOKEN=REDACTED#f" and '
                   "https://y.org/?Signature=REDACTED&amp;sig=REDACTED monkey=keep")
    for name in ("key", "apikey", "access_token", "password"):
        assert assist_redact(db_session, f"/p?{name}=v1") == f"/p?{name}=REDACTED"


def test_limit_trims(db_session):
    text = "a" * 5000
    assert assist_redact(db_session, text) == text
    assert len(assist_redact(db_session, text, limit=2000)) == 2000


def test_trims_after_scrubbing(db_session):
    store(db_session, "A", header_name="X-Key")
    text = "x" * 1990 + SECRET + "y" * 100
    out = assist_redact(db_session, text, limit=2000)
    assert len(out) <= 2000 and SECRET[:8] not in out


def test_unreadable_key_skipped(db_session, monkeypatch):
    store(db_session, "A", header_name="X-Key")
    monkeypatch.setenv("KPI_SECRET_KEY", Fernet.generate_key().decode())  # key changed
    assert assist_redact(db_session, "plain text") == "plain text"


def test_empty_text(db_session):
    assert assist_redact(db_session, "") == ""
