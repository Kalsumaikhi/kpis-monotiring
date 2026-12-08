"""The one outbound scrubber: everything the assistant sends to Anthropic passes assist_redact().

It replaces every spelling (credentials.secret_forms, plus the basic-auth token) of every
stored credential's secret, login passwords included, with ***; replaces the values of
secret-looking URL query parameters with REDACTED; then, only when `limit` is given, trims.
Trimming comes last so a secret cut at the boundary cannot leak a prefix.

A credential whose secret cannot be decrypted (KPI_SECRET_KEY unset or changed) is skipped:
the app cannot have sent it anywhere either.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import credentials as creds
from app.models import Credential as CredentialRow

EXCERPT_LIMIT = 2000
SECRET_PARAMS = ("key", "api_key", "apikey", "token", "access_token", "password", "sig", "signature")
# A parameter name right after ?, & or ; (the last covers &amp; in HTML), then its value up to
# the next separator, fragment, whitespace, quote or tag bracket.
_QUERY_SECRET = re.compile(
    r"(?<=[?&;])(" + "|".join(SECRET_PARAMS) + r")=([^&#\s\"'<>]+)", re.IGNORECASE)


def _stored_credentials(session: Session) -> list[creds.Credential]:
    try:
        fernet = creds.get_fernet()
    except creds.KeyUnavailable:
        return []
    out = []
    for row in session.scalars(select(CredentialRow)):
        try:
            secret = creds.decrypt(row.secret_enc, fernet)
        except creds.KeyUnavailable:
            continue
        out.append(creds.Credential(row.id, row.name, row.kind, row.header_name, row.prefix,
                                    row.param_name, row.username, secret))
    return out


def assist_redact(session: Session, text: str, limit: int | None = None) -> str:
    if not text:
        return text
    for cred in _stored_credentials(session):
        text = creds.redact(text, cred)
    text = _QUERY_SECRET.sub(lambda m: f"{m.group(1)}=REDACTED", text)
    if limit is not None:
        text = text[:limit]
    return text
