from urllib.parse import quote_plus

import pytest
from cryptography.fernet import Fernet

from app import credentials as creds
from app import logins
from app.assist.redact import assist_redact, build_scrubber
from app.models import Credential, LoginSession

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
                                    "https://y.org/?Signature=x%2Fy&amp;sig=1 page=keep")
    assert out == ('see "https://x.org/b?q=1&TOKEN=REDACTED#f" and '
                   "https://y.org/?Signature=REDACTED&amp;sig=REDACTED page=keep")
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


def test_strips_after_escaped_separators(db_session):
    cases = {
        "/a?q=1&amp;api_key=abc&amp;page=2": "/a?q=1&amp;api_key=REDACTED&amp;page=2",
        "/a?q=1&#38;token=abc&#x26;page=2": "/a?q=1&#38;token=REDACTED&#x26;page=2",
        "/a%3Fq%3D1%26api_key%3Dabc%26page%3D2": "/a%3Fq%3D1%26api_key%3DREDACTED%26page%3D2",
        "/a%3fkey%3dabc": "/a%3fkey%3dREDACTED",
        "/a?q=1\\u0026token=abc\\u0026page=2": "/a?q=1\\u0026token=REDACTED\\u0026page=2",
    }
    for text, want in cases.items():
        assert assist_redact(db_session, text) == want, text


def test_secret_param_names_widened(db_session):
    for name in ("client_secret", "X-Api-Key", "auth", "oauth_token", "user-passwd",
                 "refreshToken", "subscription-key", "Signature"):
        assert assist_redact(db_session, f"/p?q=1&{name}=v1") == f"/p?q=1&{name}=REDACTED", name
    plain = "/p?q=inflation&page=2&format=json&country=US&keyword=gdp"
    assert assist_redact(db_session, plain) == plain


def test_scrubs_saved_login_session(db_session):
    cred = store(db_session, "L", kind="login", secret="login-pass-word",
                 login_url="https://portal.example.org/in", username="me")
    cookie = "c00kie-value-0123456789"
    short_http_only = "ho-1234567"
    token = "local-storage-token-abcdef"
    state = {"cookies": [
        {"name": "sid", "value": cookie, "domain": "portal.example.org", "httpOnly": False},
        {"name": "h", "value": short_http_only, "domain": "portal.example.org", "httpOnly": True},
        {"name": "lang", "value": "en", "domain": "portal.example.org"},
    ], "origins": [{"origin": "https://portal.example.org",
                    "localStorage": [{"name": "jwt", "value": token},
                                     {"name": "theme", "value": "dark"}]}]}
    logins.save_state(db_session, creds.load(db_session, cred.id), state)
    assert db_session.get(LoginSession, cred.id).state_enc
    out = assist_redact(db_session, f"a {cookie} b {short_http_only} c {token} lang=en theme dark")
    assert cookie not in out and short_http_only not in out and token not in out
    assert out.endswith("lang=en theme dark")


def test_prebuilt_scrubber_reused(db_session):
    store(db_session, "A", header_name="X-Key")
    scrub = build_scrubber(db_session)
    text = f"x {SECRET} https://x.org/?token=t " + "y" * 3000
    out = assist_redact(db_session, text, limit=2000, scrubber=scrub)
    assert out == assist_redact(db_session, text, limit=2000)
    assert SECRET not in out and "token=REDACTED" in out and len(out) == 2000
    # usable without a session for a whole batch
    assert scrub(f"k {SECRET}") == "k ***"
    assert assist_redact(None, f"k {SECRET}", scrubber=scrub) == "k ***"
