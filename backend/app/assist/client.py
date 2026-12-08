"""Claude client for the assistant: settings row, key checks, prices and the usage ledger.

The key is a stored header credential (`x-api-key`), loaded with credentials.load/decrypt and
passed to the official SDK as `api_key`. base_url is fixed to api.anthropic.com so an
ANTHROPIC_BASE_URL in the environment cannot send the key elsewhere. Tests replace
`client_factory`; nothing here makes a network call until the client is used.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import anthropic
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import credentials as creds
from app.models import AssistantSettings, AssistUsage, Credential

API_HOST = "api.anthropic.com"
API_BASE_URL = f"https://{API_HOST}"
KEY_HEADER = "x-api-key"
BAD_KEY_MSG = "the Claude key must be a header key x-api-key for api.anthropic.com"

# Input and output price in USD per million tokens.
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
SEARCH_PRICE = 0.01  # USD per web search request
MODELS = tuple(PRICES)
DEFAULT_MODEL = "claude-opus-5-5"


class AssistUnavailable(Exception):
    """The assistant cannot call Claude. reason: no_key | key_missing | bad_key_kind."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def get_settings_row(session: Session) -> AssistantSettings:
    """The single settings row (id = 1), created with the defaults if missing (not committed)."""
    row = session.get(AssistantSettings, 1)
    if row is None:
        session.execute(insert(AssistantSettings).values(id=1).on_conflict_do_nothing())
        row = session.get(AssistantSettings, 1)
    return row


def key_shape_ok(row) -> bool:
    """Whether a credentials row (or Credential) is a header key x-api-key for api.anthropic.com.

    Header keys carry no host of their own (credentials.allowed_hosts is empty for them); the
    host is fixed by make_client. A prefix is refused: the SDK sends the bare key."""
    hosts = creds.allowed_hosts(row)
    return (row.kind == "header" and (row.header_name or "").lower() == KEY_HEADER
            and not row.prefix and hosts <= {API_HOST})


def key_problem(session: Session, settings: AssistantSettings | None = None) -> str | None:
    """None when the chosen key is usable, else the AssistUnavailable reason (no decryption
    of the secret into the caller's hands; an unreadable key counts as missing)."""
    settings = settings or get_settings_row(session)
    if settings.credential_id is None:
        return "no_key"
    row = session.get(Credential, settings.credential_id)
    if row is None:
        return "key_missing"
    if not key_shape_ok(row):
        return "bad_key_kind"
    try:
        creds.decrypt(row.secret_enc)
    except creds.KeyUnavailable:
        return "key_missing"
    return None


def make_client(session: Session) -> anthropic.Anthropic:
    settings = get_settings_row(session)
    reason = key_problem(session, settings)
    if reason:
        raise AssistUnavailable(reason)
    try:
        cred = creds.load(session, settings.credential_id)
    except (KeyError, creds.KeyUnavailable):
        raise AssistUnavailable("key_missing") from None
    return anthropic.Anthropic(api_key=cred.secret, base_url=API_BASE_URL)


client_factory = make_client  # tests monkeypatch this


def cost(model: str, input_tokens: int, output_tokens: int, searches: int = 0) -> float:
    """Estimated USD cost. An unknown model (e.g. a server-side fallback) is priced at the
    highest listed rates, so the cap errs on the safe side."""
    pin, pout = PRICES.get(model) or max(PRICES.values())
    return (input_tokens * pin + output_tokens * pout) / 1_000_000 + searches * SEARCH_PRICE


def _month_start(now: datetime | None) -> datetime:
    """The first of `now`'s UTC month, 00:00 UTC. A naive `now` is taken as UTC."""
    now = now or datetime.now(timezone.utc)
    now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_spend(session: Session, now: datetime | None = None) -> float:
    """USD recorded in assist_usage since the first of the current UTC month."""
    total = session.scalar(select(func.coalesce(func.sum(AssistUsage.cost_usd), 0))
                           .where(AssistUsage.at >= _month_start(now)))
    return float(total)


def _int(obj, name: str) -> int:
    return int(getattr(obj, name, None) or 0)


def record_usage(session: Session, kind: str, model: str, usage, subject: str | None = None) -> float:
    """Add one response's `usage` to the ledger (flushed, not committed) and return its cost.

    Cache writes and reads, if any, are counted as input tokens at the input price (an upper
    bound). Web searches come from usage.server_tool_use.web_search_requests when present."""
    input_tokens = (_int(usage, "input_tokens") + _int(usage, "cache_creation_input_tokens")
                    + _int(usage, "cache_read_input_tokens"))
    output_tokens = _int(usage, "output_tokens")
    searches = _int(getattr(usage, "server_tool_use", None), "web_search_requests")
    c = cost(model, input_tokens, output_tokens, searches)
    session.add(AssistUsage(kind=kind, model=model, subject=subject, cost_usd=Decimal(str(round(c, 6))),
                            input_tokens=input_tokens, output_tokens=output_tokens))
    session.flush()
    return c


def cap_left(session: Session) -> float | None:
    """USD left under the monthly cap (never negative); None when there is no cap (0)."""
    cap = float(get_settings_row(session).monthly_cap_usd)
    if cap == 0:
        return None
    return max(0.0, cap - month_spend(session))
