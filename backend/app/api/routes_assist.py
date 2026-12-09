"""Claude assistant API: settings (GET/PUT /api/assistant) and Ask Claude on a source
(POST /api/sources/{slug}/advice). Never returns the key's secret."""

from __future__ import annotations

import logging
import math
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.assist import advisor
from app.assist import client as aclient
from app.assist.matcher import KeyRejected
from app.models import Credential, Source

router = APIRouter()
log = logging.getLogger(__name__)

MAX_CAP_USD = 1_000_000
MIN_CAP_USD = 0.01  # a smaller non-zero cap would be stored as 0, which means no cap


class AssistantPut(BaseModel):
    credential_id: int | None = Field(None, ge=1, le=2**63 - 1)  # bigint range
    model: str | None = None
    web_search: bool | None = None
    monthly_cap_usd: float | None = None


def _json(session: Session) -> dict:
    s = aclient.get_settings_row(session)
    reason = aclient.key_problem(session, s)
    key = session.get(Credential, s.credential_id) if s.credential_id is not None else None
    return {
        "ready": reason is None, "reason": reason,
        "credential_id": s.credential_id, "key_name": key.name if key else None,
        "model": s.model, "models": list(aclient.MODELS), "web_search": s.web_search,
        "monthly_cap_usd": float(s.monthly_cap_usd),
        "month_spend_usd": round(aclient.month_spend(session), 6),
    }


@router.get("/assistant")
def get_assistant(session: Session = Depends(get_session)):
    out = _json(session)
    session.commit()  # keeps the settings row if this read created it
    return out


@router.put("/assistant")
def put_assistant(body: AssistantPut, session: Session = Depends(get_session)):
    data = body.model_dump(exclude_unset=True)
    if "model" in data and data["model"] not in aclient.MODELS:
        raise HTTPException(422, f"unknown model; choose one of {', '.join(aclient.MODELS)}")
    if "web_search" in data and data["web_search"] is None:
        raise HTTPException(422, "web_search must be true or false")
    if "monthly_cap_usd" in data:
        cap = data["monthly_cap_usd"]
        if (cap is None or not math.isfinite(cap) or not (cap == 0 or cap >= MIN_CAP_USD)
                or cap > MAX_CAP_USD):
            raise HTTPException(
                422, f"monthly_cap_usd must be 0 (no cap) or {MIN_CAP_USD} to {MAX_CAP_USD}")
    if data.get("credential_id") is not None:
        key = session.get(Credential, data["credential_id"])
        if key is None:
            raise HTTPException(404, "key not found")
        if not aclient.key_shape_ok(key):
            raise HTTPException(422, aclient.BAD_KEY_MSG)
    s = aclient.get_settings_row(session)
    if "credential_id" in data:
        s.credential_id = data["credential_id"]
    if "model" in data:
        s.model = data["model"]
    if "web_search" in data:
        s.web_search = data["web_search"]
    if "monthly_cap_usd" in data:
        s.monthly_cap_usd = Decimal(str(round(data["monthly_cap_usd"], 2)))
    session.commit()
    return _json(session)


NOT_READY = {
    "no_key": "no Claude key chosen: pick one on the Claude assistant card",
    "key_missing": "Claude key missing",
    "bad_key_kind": aclient.BAD_KEY_MSG,
}


@router.post("/sources/{slug}/advice")
def source_advice(slug: str, session: Session = Depends(get_session)):
    """Ask Claude to review one source. 404 unknown slug, 422 not ready or key rejected,
    402 monthly cap reached, 429 within 60 s of the last call for the slug, 502/503 when
    Claude fails. The advice is returned, not stored."""
    try:
        if session.scalar(select(Source.id).where(Source.slug == slug)) is None:
            raise HTTPException(404, "source not found")
        reason = aclient.key_problem(session)
        left = aclient.cap_left(session)
        session.commit()  # keeps the settings row if this read created it
        if reason:
            raise HTTPException(422, NOT_READY.get(reason, reason))
        if left is not None and left <= 0:
            raise HTTPException(402, "monthly cap reached")
        wait, token = advisor.claim(session, slug)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - setup failure: a clean message, not a bare 500
        session.rollback()
        log.warning("advice setup for %s failed: %s", slug, type(e).__name__)
        raise HTTPException(503, f"unexpected error ({type(e).__name__}), try again") from None
    if wait:
        raise HTTPException(429, f"try again in {wait} s", headers={"Retry-After": str(wait)})
    billed = False
    try:
        client = aclient.client_factory(session)
        out = advisor.advise(session, slug, client)
        billed = True
        return out
    except aclient.AssistUnavailable as e:
        raise HTTPException(422, NOT_READY.get(e.reason, e.reason)) from None
    except KeyRejected:
        raise HTTPException(422, "Claude key rejected") from None
    except advisor.UnknownSource:  # deleted since the check above
        raise HTTPException(404, "source not found") from None
    except advisor.AdviceError as e:
        billed = e.billed
        raise HTTPException(e.status, e.message) from None
    except Exception as e:  # noqa: BLE001 - settings, scrubber, context: never a bare 500
        session.rollback()
        log.warning("advice for %s failed: %s", slug, type(e).__name__)
        raise HTTPException(503, f"unexpected error ({type(e).__name__}), try again") from None
    finally:
        if not billed:
            advisor.release(slug, token)
        advisor.finish(slug)
