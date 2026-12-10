"""Claude assistant API: settings (GET/PUT /api/assistant), Ask Claude on a source
(POST /api/sources/{slug}/advice) and Add KPIs with Claude (/api/assist/...: parse, batches,
rows, add). Never returns the key's secret."""

from __future__ import annotations

import json
import logging
import math
from decimal import Decimal

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.api.routes_credentials import _used_by
from app.api.util import iso
from app.assist import advisor, batches, matcher, parse
from app.assist import client as aclient
from app.assist.matcher import KeyRejected
from app.models import AssistBatch, AssistRow, Credential, Source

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
    spend, tokens_in, tokens_out = aclient.month_usage(session)
    return {
        "ready": reason is None, "reason": reason,
        "credential_id": s.credential_id, "key_name": key.name if key else None,
        "model": s.model, "models": list(aclient.MODELS), "web_search": s.web_search,
        "web_search_unavailable_at": iso(s.web_search_unavailable_at),
        "monthly_cap_usd": float(s.monthly_cap_usd),
        "month_spend_usd": round(spend, 6),
        "month_input_tokens": tokens_in, "month_output_tokens": tokens_out,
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
        # the Claude key is sent only to api.anthropic.com: never one a source or KPI sends
        if _used_by(session, [key.id]):
            raise HTTPException(409, aclient.KEY_IN_USE_MSG)
    s = aclient.get_settings_row(session)
    if "credential_id" in data:
        if data["credential_id"] != s.credential_id:
            s.web_search_unavailable_at = None  # another key may be another organisation
        s.credential_id = data["credential_id"]
    if "model" in data:
        s.model = data["model"]
    if "web_search" in data:
        if data["web_search"] != s.web_search:
            s.web_search_unavailable_at = None  # toggled: try web search afresh
        s.web_search = data["web_search"]
    if "monthly_cap_usd" in data:
        s.monthly_cap_usd = Decimal(str(round(data["monthly_cap_usd"], 2)))
    session.commit()
    return _json(session)


NOT_READY = aclient.NOT_READY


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


# --- batches: Add KPIs with Claude (plan Task 4) --------------------------------------

MAX_PARSE_TEXT = parse.MAX_TEXT
MAX_UPLOAD = 2 * 1024 * 1024
MULTIPART_OVERHEAD = 64 * 1024  # boundaries and part headers around the file
MAX_JSON_BODY = 8 * MAX_PARSE_TEXT  # escaped JSON of MAX_PARSE_TEXT characters, generously
MAX_POSTED_ROWS = 1000  # before merging duplicates; more than parse.MAX_ROWS is refused anyway


class RowIn(BaseModel):
    kpi_name: str
    source_name: str
    notes: str | None = None


class BatchIn(BaseModel):
    rows: list[RowIn] = Field(..., min_length=1, max_length=MAX_POSTED_ROWS)


class AddIn(BaseModel):
    row_ids: list[int] = Field(..., min_length=1, max_length=parse.MAX_ROWS)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProposalBase(_Strict):
    """The `propose` tool's fields (matcher.PROPOSE_TOOL), for the owner's edits."""
    kind: Literal["builtin", "covered", "custom", "none"]
    source_slug: str | None = Field(None, max_length=100)
    series_id: str | None = Field(None, max_length=200)
    indicator: str | None = Field(None, max_length=200)
    url: str | None = Field(None, max_length=2048)
    page_kind: Literal["auto", "page", "api"] = "auto"
    selector: str | None = Field(None, max_length=500)
    kpi_name: str = Field("", max_length=200)
    confidence: Literal["high", "medium", "low"] = "high"
    needs_key: bool = False
    needs_licence: bool = False
    notes: str = Field("", max_length=matcher.NOTES_MAX)


class Proposal(ProposalBase):
    alternatives: list[ProposalBase] = Field(default_factory=list,
                                             max_length=matcher.MAX_ALTERNATIVES)


class RowPatch(_Strict):
    proposal: Proposal


def _f(v) -> float | None:
    return None if v is None else float(v)


def _row_json(r: AssistRow) -> dict:
    reason = batches.addable_reason(r)
    return {
        "id": r.id, "batch_id": r.batch_id, "position": r.position,
        "kpi_name": r.kpi_name, "source_name": r.source_name, "notes": r.notes,
        "status": r.status, "proposal": r.proposal, "test": r.test, "advice": r.advice,
        "confidence": r.confidence, "error": r.error, "cost_usd": float(r.cost_usd or 0),
        "kpi_name_to_save": batches.kpi_name_to_save(r),
        "added_at": iso(r.added_at), "addable": reason is None,
        "not_addable_reason": reason,
    }


def _batch_json(session: Session, b: AssistBatch) -> dict:
    counts = dict(session.execute(
        select(AssistRow.status, func.count()).where(AssistRow.batch_id == b.id)
        .group_by(AssistRow.status)).all())
    added = session.scalar(select(func.count()).where(
        AssistRow.batch_id == b.id, AssistRow.added_at.is_not(None)))
    return {
        "id": b.id, "status": b.status, "error": b.error,
        "created_at": iso(b.created_at), "started_at": iso(b.started_at),
        "finished_at": iso(b.finished_at),
        "estimate_usd": _f(b.estimate_usd), "budget_usd": _f(b.budget_usd),
        "cost_usd": float(b.cost_usd or 0), "input_tokens": b.input_tokens,
        "output_tokens": b.output_tokens, "search_requests": b.search_requests,
        "total": sum(counts.values()), "counts": counts, "added": added,
    }


def _batch_or_404(session: Session, batch_id: int) -> AssistBatch:
    b = session.get(AssistBatch, batch_id)
    if b is None:
        raise HTTPException(404, "batch not found")
    return b


def _too_large(request: Request, limit: int) -> bool:
    try:
        return int(request.headers.get("content-length") or 0) > limit
    except ValueError:
        return True


async def _read_body(request: Request, limit: int) -> bytes:
    """The request body, refused with 413 once it passes `limit` bytes (also without a
    Content-Length)."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(413, "request too large")
    return bytes(data)


@router.post("/assist/parse")
async def parse_input(request: Request):
    """JSON {"text": "..."} or a multipart `file` (.xlsx/.csv). Returns
    {rows, invalid, merged_duplicates}; 422 for an unreadable input or over 200 rows, 413
    for an oversized file or text (refused on Content-Length before reading)."""
    ctype = request.headers.get("content-type", "")
    try:
        if ctype.startswith("multipart/form-data"):
            if _too_large(request, MAX_UPLOAD + MULTIPART_OVERHEAD):
                raise HTTPException(413, "file too large (max 2 MB)")
            if request.headers.get("content-length") is None:
                raise HTTPException(411, "Content-Length required")
            form = await request.form(max_files=1, max_fields=5)
            f = form.get("file")
            if f is None or isinstance(f, str):
                raise HTTPException(422, "send a file or {\"text\": ...}")
            data = await f.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                raise HTTPException(413, "file too large (max 2 MB)")
            return parse.parse_file(f.filename or "", data)
        if _too_large(request, MAX_JSON_BODY):
            raise HTTPException(413, "text too long (max 1,000,000 characters)")
        raw = await _read_body(request, MAX_JSON_BODY)
        try:
            body = json.loads(raw)
        except ValueError:
            raise HTTPException(422, "send a file or {\"text\": ...}") from None
        txt = body.get("text") if isinstance(body, dict) else None
        if not isinstance(txt, str):
            raise HTTPException(422, "send a file or {\"text\": ...}")
        if len(txt) > MAX_PARSE_TEXT:
            raise HTTPException(413, "text too long (max 1,000,000 characters)")
        return parse.parse_paste(txt)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None


@router.post("/assist/batches", status_code=201)
def create_batch(body: BatchIn, session: Session = Depends(get_session)):
    try:
        rows = parse.check_rows([r.model_dump() for r in body.rows])
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    b = AssistBatch(status="draft")
    session.add(b)
    session.flush()
    for n, r in enumerate(rows):
        session.add(AssistRow(batch_id=b.id, position=n, **r))
    est = batches.estimate(session, len(rows))
    session.commit()
    return {"id": b.id, "rows": len(rows), "estimate_usd": est,
            "minutes": batches.minutes(len(rows))}


@router.post("/assist/batches/{batch_id}/start")
def start_batch(batch_id: int, session: Session = Depends(get_session)):
    b = batches.start(session, batch_id)
    return _batch_json(session, b)


@router.get("/assist/batches")
def list_batches(limit: int = Query(10, ge=1, le=50), session: Session = Depends(get_session)):
    bs = session.scalars(select(AssistBatch).order_by(AssistBatch.created_at.desc(),
                                                      AssistBatch.id.desc()).limit(limit))
    return [_batch_json(session, b) for b in bs]


@router.get("/assist/batches/{batch_id}")
def get_batch(batch_id: int, session: Session = Depends(get_session)):
    b = _batch_or_404(session, batch_id)
    rows = session.scalars(select(AssistRow).where(AssistRow.batch_id == b.id)
                           .order_by(AssistRow.position, AssistRow.id))
    return {**_batch_json(session, b), "rows": [_row_json(r) for r in rows]}


@router.patch("/assist/rows/{row_id}")
def patch_row(row_id: int, body: RowPatch, session: Session = Depends(get_session)):
    return _row_json(batches.patch_row(session, row_id, body.proposal.model_dump()))


@router.post("/assist/rows/{row_id}/retry")
def retry_row(row_id: int, session: Session = Depends(get_session)):
    return _row_json(batches.retry(session, row_id))


@router.post("/assist/batches/{batch_id}/add")
def add_selected(batch_id: int, body: AddIn, session: Session = Depends(get_session)):
    return batches.add_rows(session, batch_id, body.row_ids)
