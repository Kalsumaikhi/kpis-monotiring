"""The one outbound scrubber: everything the assistant sends to Anthropic passes assist_redact().

It replaces with ***, in every spelling credentials.secret_forms knows:
- every stored credential's secret (login passwords included) and basic-auth token;
- the cookie values and localStorage values of saved login sessions, with the same length
  thresholds the watch fetcher uses for cookies (logins.MIN_ANY_COOKIE, and
  MIN_HTTPONLY_COOKIE for httpOnly cookies), so short values like "en" are left alone.

Then it replaces the values of secret-looking URL query parameters with REDACTED. Last, only
when `limit` is given, it trims, so a secret cut at the boundary cannot leak a prefix.

build_scrubber(session) decrypts and compiles all of this once; a batch passes the result as
`scrubber=` (or calls it directly) instead of rebuilding it per string. A credential or
session that cannot be decrypted (KPI_SECRET_KEY unset or changed) is skipped: the app cannot
have sent it anywhere either.
"""

from __future__ import annotations

import json
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import credentials as creds
from app.logins import MIN_ANY_COOKIE, MIN_HTTPONLY_COOKIE
from app.models import Credential as CredentialRow, LoginSession

EXCERPT_LIMIT = 2000
# A parameter whose name ends in one of these (case-insensitive), e.g. api_key, X-Api-Key,
# client_secret, oauth_token, refreshToken. Over-matching (e.g. "monkey") only over-redacts.
SECRET_NAME = r"[\w-]*(?:key|token|secret|password|passwd|sig|signature|auth)"
# Separators, raw or escaped: ? & ; (the ; also closes &amp; &#38; &#x26;), %3F %26, &.
_SEP = r"(?:[?&;]|%3[fF]|%26|\\u0026)"
_EQ = r"(?:=|%3[dD])"
# The value runs to the next separator (raw or escaped), fragment, whitespace, quote or bracket.
_VALUE = r"(?:(?!%26|\\u0026)[^&#\s\"'<>\\])+"
_QUERY_SECRET = re.compile(f"({_SEP}{SECRET_NAME}{_EQ})({_VALUE})", re.IGNORECASE)


class Scrubber:
    """A compiled scrubber; call it as scrubber(text, limit=None)."""

    def __init__(self, secrets_rx: re.Pattern | None):
        self._rx = secrets_rx

    def __call__(self, text: str, limit: int | None = None) -> str:
        if not text:
            return text
        if self._rx is not None:
            text = self._rx.sub("***", text)
        text = _QUERY_SECRET.sub(lambda m: f"{m.group(1)}REDACTED", text)
        if limit is not None:
            text = text[:limit]
        return text


def _session_values(state) -> set[str]:
    """Cookie and localStorage values worth scrubbing from a saved login state."""
    values: set[str] = set()
    if not isinstance(state, dict):
        return values
    for c in state.get("cookies") or []:
        if not isinstance(c, dict):
            continue
        v = str(c.get("value") or "")
        if len(v) >= MIN_ANY_COOKIE or (c.get("httpOnly") and len(v) >= MIN_HTTPONLY_COOKIE):
            values.add(v)
    for o in state.get("origins") or []:
        for item in (o.get("localStorage") or []) if isinstance(o, dict) else []:
            v = str(item.get("value") or "") if isinstance(item, dict) else ""
            if len(v) >= MIN_ANY_COOKIE:
                values.add(v)
    return values


def build_scrubber(session: Session) -> Scrubber:
    try:
        fernet = creds.get_fernet()
    except creds.KeyUnavailable:
        return Scrubber(None)
    forms: set[str] = set()
    for row in session.scalars(select(CredentialRow)):
        try:
            secret = creds.decrypt(row.secret_enc, fernet)
        except creds.KeyUnavailable:
            continue
        cred = creds.Credential(row.id, row.name, row.kind, row.header_name, row.prefix,
                                row.param_name, row.username, secret)
        forms.update(creds._forms(cred))
    for blob in session.scalars(select(LoginSession.state_enc)
                                .where(LoginSession.state_enc.is_not(None))):
        try:
            state = json.loads(creds.decrypt(blob, fernet))
        except (creds.KeyUnavailable, ValueError):
            continue
        for v in _session_values(state):
            forms |= creds.secret_forms(v)
    forms.discard("")
    return Scrubber(creds._compile(forms))


def assist_redact(session: Session | None, text: str, limit: int | None = None,
                  scrubber: Scrubber | None = None) -> str:
    """The single-string entry point: scrub one text (building a Scrubber unless one is
    given). Code that scrubs many strings builds one with build_scrubber and reuses it."""
    if not text:
        return text
    if scrubber is None:
        scrubber = build_scrubber(session)
    return scrubber(text, limit)
